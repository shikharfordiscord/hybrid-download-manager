"""Shared Qt controls, icons, transfer rendering, and dialogs."""

from __future__ import annotations

from collections import deque
from functools import lru_cache
from urllib.parse import urlsplit

from PyQt6.QtCore import QModelIndex, QPointF, QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleFactory,
    QTextEdit,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from download_controller import DownloadType
from hydownload.ui.motion import MotionDialog, MotionTabs, Transition
from platform_service import (
    get_resource_path,
    get_sleep_label,
    register_magnet_handler,
    register_torrent_file_association,
)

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
COLOR_WARN = "#D29922"

ROLE_KIND = Qt.ItemDataRole.UserRole + 1
ROLE_ID = Qt.ItemDataRole.UserRole + 2
ROLE_PROTOCOL = Qt.ItemDataRole.UserRole + 3
ROLE_PROGRESS = Qt.ItemDataRole.UserRole + 4
ROLE_IS_COMPLETE = Qt.ItemDataRole.UserRole + 5
ROLE_ETA_BADGE = Qt.ItemDataRole.UserRole + 6
ROLE_STATUS_RAW = Qt.ItemDataRole.UserRole + 7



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
        ["Inter", "SF Pro Text", "Segoe UI", "Helvetica Neue", "Arial"],
        app.font().family(),
    )
    mono_family = _pick_font_family(
        ["SF Mono", "JetBrains Mono", "Consolas", "Menlo", "Courier New"],
        "monospace",
    )
    ui_font = QFont(ui_family, 11)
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



@lru_cache(maxsize=96)
def make_vector_icon(kind: str, color: str = COLOR_TEXT, size: int = 16) -> QIcon:
    """Draw crisp 1.5px stroke outline icons identically on macOS & Windows."""
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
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
        for angle in range(0, 360, 60):
            p.save()
            p.translate(cx, cy)
            p.rotate(angle)
            p.drawLine(QPointF(0, -s * .38), QPointF(0, -s * .28))
            p.restore()
        p.drawEllipse(QPointF(cx, cy), s * .27, s * .27)
        p.drawEllipse(QPointF(cx, cy), s * .10, s * .10)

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

    elif kind == "chevron_right":
        p.drawLine(QPointF(s * .38, s * .24), QPointF(s * .64, s * .5))
        p.drawLine(QPointF(s * .64, s * .5), QPointF(s * .38, s * .76))

    elif kind == "terminal":
        p.drawRoundedRect(QRectF(m, s * 0.22, s - 2 * m, s * 0.56), 2.0, 2.0)
        p.drawLine(QPointF(s * 0.30, s * 0.42), QPointF(s * 0.42, s * 0.52))
        p.drawLine(QPointF(s * 0.42, s * 0.52), QPointF(s * 0.30, s * 0.62))
        p.drawLine(QPointF(s * 0.48, s * 0.62), QPointF(s * 0.66, s * 0.62))

    elif kind == "plus":
        p.drawLine(QPointF(s * .5, m), QPointF(s * .5, s - m))
        p.drawLine(QPointF(m, s * .5), QPointF(s - m, s * .5))

    elif kind == "search":
        p.drawEllipse(QPointF(s * .43, s * .43), s * .25, s * .25)
        p.drawLine(QPointF(s * .61, s * .61), QPointF(s * .84, s * .84))

    elif kind == "more":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        for x in (.24, .5, .76):
            p.drawEllipse(QPointF(s * x, s * .5), s * .055, s * .055)

    elif kind == "retry":
        p.drawArc(QRectF(s * .2, s * .2, s * .6, s * .6), 48 * 16, 290 * 16)
        p.drawLine(QPointF(s * .9, s * .23), QPointF(s * .72, s * .34))
        p.drawLine(QPointF(s * .72, s * .34), QPointF(s * .72, s * .15))

    elif kind == "clock":
        p.drawEllipse(QPointF(s * .5, s * .5), s * .34, s * .34)
        p.drawLine(QPointF(s * .5, s * .5), QPointF(s * .5, s * .29))
        p.drawLine(QPointF(s * .5, s * .5), QPointF(s * .66, s * .57))

    elif kind == "alert":
        p.drawEllipse(QPointF(s * .5, s * .5), s * .34, s * .34)
        p.drawLine(QPointF(s * .5, s * .31), QPointF(s * .5, s * .53))
        p.drawPoint(QPointF(s * .5, s * .67))

    p.end()
    return QIcon(pm)



class SparklineWidget(QWidget):
    """Live transfer throughput over a rolling sample window."""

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
        p.setBrush(QColor(91, 140, 255, 38))
        p.drawPath(fill_path)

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



def label(text: str = "", style: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if style:
        widget.setObjectName(style)
    return widget


def icon_button(icon: str, text: str) -> QPushButton:
    button = QPushButton()
    button.setObjectName("IconButton")
    button.setFixedSize(34, 34)
    button.setIcon(make_vector_icon(icon, COLOR_MUTED))
    button.setIconSize(QSize(16, 16))
    button.setToolTip(text)
    button.setAccessibleName(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


class PlaybackButton(QPushButton):
    """Morph the two halves of a play triangle into parallel pause bars."""

    def __init__(self):
        super().__init__()
        self.setObjectName("ToolbarIconBtn")
        self.setFixedSize(32, 32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._position = 0.
        self._motion = Transition(self, self._paint_position)
        self.action = None
        self.set_action("")

    def set_action(self, action):
        if action == self.action:
            return
        self.action = action
        caption = {"pause": "Pause selected transfers", "resume": "Resume selected transfers"}
        self.setEnabled(bool(action))
        self.setAccessibleName(caption.get(action, "Pause or resume selected transfers"))
        self.setToolTip(caption.get(action, "Select a running or paused transfer"))
        self._motion.play(self._position, float(action == "pause"), 125)

    def _paint_position(self, value):
        self._position = value
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(self.rect().center().x() + 1, self.rect().center().y() + 1)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLOR_TEXT if self.isEnabled() else COLOR_MUTED))
        t = self._position
        if not t:
            painter.drawPolygon(QPolygonF([QPointF(-4, -6), QPointF(6, 0), QPointF(-4, 6)]))
            return
        for left, right, outer, inner in ((-4-t, 1-3*t, 6, 3+3*t), (1+t, 6-t, 3+3*t, 6*t)):
            painter.drawPolygon(QPolygonF([
                QPointF(left, -outer), QPointF(right, -inner),
                QPointF(right, inner), QPointF(left, outer),
            ]))


class ProfilePicker(QComboBox):
    """Use a list below the control on every platform, including macOS."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ModeSwitch")
        # macOS otherwise lays out a checkmark menu over the selected text.
        style = QStyleFactory.create("Fusion")
        style.setParent(self)
        self.setStyle(style)
        self.setItemDelegate(QStyledItemDelegate(self))

    def showPopup(self):
        view = self.view()
        view.ensurePolished()
        frame = 2 * view.frameWidth()
        rows = sum(view.sizeHintForRow(i) for i in range(self.count()))
        view.setMinimumSize(max(self.width(), view.sizeHintForColumn(0) + frame), rows + frame)
        super().showPopup()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        icon_rect = QRect(self.width() - 23, self.height() // 2 - 6, 12, 12)
        make_vector_icon("chevron_down", COLOR_MUTED, 12).paint(painter, icon_rect)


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


    @staticmethod
    def row_action(index):
        primary = index.siblingAtColumn(0)
        eta = index.siblingAtColumn(3)
        status = eta.data(ROLE_STATUS_RAW)
        if primary.data(ROLE_KIND) == "repack_part":
            return ""
        if eta.data(ROLE_ETA_BADGE) == "Paused":
            return "play"
        if status in ("active", "waiting", "seeding", "queued", "downloading", "fetching metadata"):
            if index.siblingAtColumn(4).data(ROLE_IS_COMPLETE) and status != "seeding":
                return ""
            return "pause"
        if status in ("paused", "error", "authentication required", "retrying"):
            return "retry" if status in ("error", "authentication required") else "play"
        return ""


class TransferTree(QTreeWidget):
    row_action_requested = pyqtSignal(str)

    def drawBranches(self, painter, rect, index):
        if not self.model().hasChildren(index):
            return
        glyph = "chevron_down" if self.isExpanded(index) else "chevron_right"
        icon_rect = QRect(rect.right() - 13, rect.center().y() - 5, 11, 11)
        make_vector_icon(glyph, COLOR_MUTED, 11).paint(painter, icon_rect)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.row_action_requested.emit("details")
            return
        if event.key() == Qt.Key.Key_Space:
            index = self.currentIndex()
            if index.isValid():
                action = self.itemDelegate().row_action(index)
                if action:
                    self.row_action_requested.emit(action)
                    return
        super().keyPressEvent(event)


class AddDownloadDialog(MotionDialog):
    """Collect links, torrent files, and options for detected split archives."""

    def __init__(self, parent, default_dir, initial_text="", parse_archives=None):
        super().__init__(parent)
        self.setWindowTitle("New Download")
        self.setMinimumWidth(530)
        self.setAcceptDrops(True)
        self._parse_archives = parse_archives
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label("New Download", "DialogTitle"))
        layout.addWidget(label("Paste one link per line or drop a .torrent file.", "Muted"))
        self.input_edit = QTextEdit()
        self.input_edit.setAcceptRichText(False)
        self.input_edit.setPlaceholderText("https://… or magnet:?…")
        self.input_edit.setAccessibleName("Download sources")
        self.input_edit.setMinimumHeight(114)
        layout.addWidget(self.input_edit)
        row = QHBoxLayout()
        self.lbl_detected = label(style="Muted")
        row.addWidget(self.lbl_detected, 1)
        torrent = QPushButton("Browse .torrent…")
        torrent.clicked.connect(self._browse_torrent)
        row.addWidget(torrent)
        layout.addLayout(row)

        layout.addWidget(label("Save to"))
        row = QHBoxLayout()
        self.dir_field = QLineEdit(str(default_dir))
        self.dir_field.setAccessibleName("Download folder")
        choose = QPushButton("Choose…")
        choose.clicked.connect(lambda: choose_folder(self, self.dir_field))
        row.addWidget(self.dir_field, 1)
        row.addWidget(choose)
        layout.addLayout(row)

        self.grp_archive = QGroupBox("Split archive options")
        archive = QVBoxLayout(self.grp_archive)
        self.chk_sequential = QCheckBox("Download one part at a time")
        self.chk_auto_verify = QCheckBox("Verify checksums where available")
        self.chk_auto_verify.setChecked(True)
        self.chk_auto_extract = QCheckBox("Extract automatically after download")
        for checkbox in (self.chk_sequential, self.chk_auto_verify, self.chk_auto_extract):
            archive.addWidget(checkbox)
        layout.addWidget(self.grp_archive)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.btn_add = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.btn_add.setText("Add to Queue")
        self.btn_add.setObjectName("DialogPrimaryBtn")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.input_edit.textChanged.connect(self._on_text_changed)
        self.input_edit.setPlainText(initial_text)
        self._on_text_changed()
        self.input_edit.setFocus()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event):
        payload = event.mimeData()
        lines = [u.toLocalFile() or u.toString() for u in payload.urls()] if payload.hasUrls() else [payload.text()]
        self.input_edit.setPlainText("\n".join(filter(None, [self.input_edit.toPlainText().strip(), *lines])))
        event.acceptProposedAction()

    def _browse_torrent(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Open Torrent Files", "", "Torrent Files (*.torrent)")
        if paths:
            self.input_edit.setPlainText("\n".join(paths))

    def _on_text_changed(self):
        raw = self.input_edit.toPlainText().strip()
        lines = [line.strip("<>\"' \t") for line in raw.splitlines() if line.strip()]
        groups = self._parse_archives(raw) if self._parse_archives and len(lines) > 1 else {}
        self.grp_archive.setVisible(bool(groups))
        self.btn_add.setEnabled(bool(lines))
        if groups:
            parts = sum(len(group) for group in groups.values())
            count = len(groups)
            self.lbl_detected.setText(f"{count} archive {'group' if count == 1 else 'groups'} · {parts} parts")
        elif len(lines) == 1:
            try:
                dtype = DownloadType.detect(lines[0])
                self.lbl_detected.setText({
                    DownloadType.HTTP: "Direct download", DownloadType.MAGNET: "Magnet link",
                    DownloadType.TORRENT: "Torrent file",
                }[dtype])
            except ValueError:
                self.lbl_detected.setText("Enter a valid URL or torrent file")
                self.btn_add.setEnabled(False)
        else:
            self.lbl_detected.setText(f"{len(lines)} sources" if lines else "")


def choose_folder(parent, field: QLineEdit):
    directory = QFileDialog.getExistingDirectory(parent, "Choose Download Folder", field.text())
    if directory:
        field.setText(directory)


class SettingsDialog(MotionDialog):
    rotate_requested = pyqtSignal()

    def __init__(self, parent, download_dir, clipboard_enabled, sleep_enabled, pairing_token,
                 endpoint, seed, diagnostics):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(600)
        self.resize(635, 430)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label("Settings", "DialogTitle"))
        self.tabs = MotionTabs()
        self.tabs.addTab(self._general(download_dir, clipboard_enabled, sleep_enabled, seed), "General")
        self.tabs.addTab(self._network(endpoint), "Network")
        self.tabs.addTab(self._browser(pairing_token), "Browser")
        self.tabs.addTab(self._diagnostics(diagnostics), "Diagnostics")
        layout.addWidget(self.tabs, 1)
        self.validation = label("", "ErrorLabel")
        self.validation.setWordWrap(True)
        self.validation.hide()
        layout.addWidget(self.validation)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("DialogPrimaryBtn")
        buttons.accepted.connect(self._validate)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _panel():
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 16, 14, 12)
        layout.setSpacing(12)
        return panel, layout

    def _general(self, download_dir, clipboard_enabled, sleep_enabled, seed):
        panel, layout = self._panel()
        layout.addWidget(label("Default download folder"))
        row = QHBoxLayout()
        self.dir_field = QLineEdit(str(download_dir))
        self.dir_field.setAccessibleName("Default download folder")
        choose = QPushButton("Choose…")
        choose.clicked.connect(lambda: choose_folder(self, self.dir_field))
        row.addWidget(self.dir_field, 1)
        row.addWidget(choose)
        layout.addLayout(row)
        self.chk_clipboard = QCheckBox("Suggest downloads from the clipboard")
        self.chk_clipboard.setChecked(clipboard_enabled)
        self.chk_sleep = QCheckBox(get_sleep_label())
        self.chk_sleep.setChecked(sleep_enabled)
        self.chk_seed = QCheckBox("Seed completed torrents")
        self.chk_seed.setChecked(seed)
        for checkbox in (self.chk_clipboard, self.chk_sleep, self.chk_seed):
            layout.addWidget(checkbox)
        layout.addStretch()
        handlers = QPushButton("Register magnet links and .torrent files")
        handlers.clicked.connect(self._register_handlers)
        layout.addWidget(handlers, 0, Qt.AlignmentFlag.AlignLeft)
        return panel

    def _network(self, endpoint):
        panel, layout = self._panel()
        self.chk_endpoint = QCheckBox("Use an independent HTTPS latency endpoint")
        self.chk_endpoint.setChecked(bool(endpoint))
        explanation = label(
            "Smart Balance can time a TCP connection to an HTTPS server you choose. "
            "The server can see your IP address. HyDownload measures connection time only.", "Muted"
        )
        explanation.setWordWrap(True)
        self.endpoint_field = QLineEdit(endpoint or "")
        self.endpoint_field.setPlaceholderText("https://monitor.example.com")
        self.endpoint_field.setAccessibleName("Independent HTTPS latency endpoint")
        self.endpoint_field.setEnabled(self.chk_endpoint.isChecked())
        self.chk_endpoint.toggled.connect(self.endpoint_field.setEnabled)
        layout.addWidget(self.chk_endpoint)
        layout.addWidget(explanation)
        layout.addWidget(self.endpoint_field)
        layout.addStretch()
        return panel

    def _browser(self, token):
        panel, layout = self._panel()
        instructions = label(
            "Open your browser’s extensions page, enable Developer mode, then choose Load unpacked. "
            "Select the extension folder and paste the pairing token into the companion extension.", "Muted"
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        folder = QPushButton("Copy Extension Folder")
        folder.clicked.connect(lambda: QApplication.clipboard().setText(str(get_resource_path("extension"))))
        layout.addWidget(folder, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(label("Pairing token"))
        self.token_field = QLineEdit(token)
        self.token_field.setReadOnly(True)
        self.token_field.setAccessibleName("Browser pairing token")
        self.token_field.setEchoMode(QLineEdit.EchoMode.Password)
        copy = QPushButton("Copy Token")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.token_field.text()))
        rotate = QPushButton("Rotate Token…")
        rotate.clicked.connect(self._confirm_rotation)
        row = QHBoxLayout()
        row.addWidget(self.token_field, 1)
        row.addWidget(copy)
        row.addWidget(rotate)
        layout.addLayout(row)
        layout.addStretch()
        return panel

    def _diagnostics(self, diagnostics):
        panel, layout = self._panel()
        self.diagnostics = QTextEdit()
        self.diagnostics.setReadOnly(True)
        self.diagnostics.setAccessibleName("Connection diagnostics")
        self.diagnostics.setPlainText(diagnostics)
        layout.addWidget(self.diagnostics)
        copy = QPushButton("Copy Diagnostics")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.diagnostics.toPlainText()))
        layout.addWidget(copy, 0, Qt.AlignmentFlag.AlignLeft)
        return panel

    def _confirm_rotation(self):
        answer = QMessageBox.question(
            self, "Rotate Pairing Token",
            "This immediately disconnects paired extensions. Paste the new token into each extension to reconnect.",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.rotate_requested.emit()

    @property
    def endpoint(self):
        return self.endpoint_field.text().strip() if self.chk_endpoint.isChecked() else ""

    def _validate(self):
        if self.chk_endpoint.isChecked():
            try:
                address = urlsplit(self.endpoint)
                valid = (
                    address.scheme == "https" and address.hostname and address.username is None
                    and address.password is None and address.path in ("", "/")
                    and not any(character.isspace() or character in "\\?#" for character in self.endpoint)
                )
                valid = valid and address.port != 0
            except ValueError:
                valid = False
            if not valid:
                self.validation.setText("Enter an HTTPS origin with a host, such as https://monitor.example.com.")
                self.validation.show()
                self.tabs.setCurrentIndex(1)
                self.endpoint_field.setFocus()
                return
        self.accept()

    def _register_handlers(self):
        magnet_ok, magnet_message = register_magnet_handler()
        torrent_ok, torrent_message = register_torrent_file_association()
        show = QMessageBox.information if magnet_ok and torrent_ok else QMessageBox.warning
        show(self, "Default Handlers", f"{magnet_message}\n{torrent_message}")


class FileSelectionDialog(MotionDialog):
    """Choose torrent file indices while retaining the engine's current selection."""

    def __init__(self, parent, filenames: list[str], selected: list[int]):
        super().__init__(parent)
        self.setWindowTitle("Select Torrent Files")
        self.resize(550, 390)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        layout.addWidget(label("Select Torrent Files", "DialogTitle"))
        self.files = QListWidget()
        self.files.setAccessibleName("Torrent files")
        selected_set = set(selected)
        for index, filename in enumerate(filenames, 1):
            item = QListWidgetItem(filename)
            item.setToolTip(filename)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if index in selected_set else Qt.CheckState.Unchecked)
            self.files.addItem(item)
        layout.addWidget(self.files, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setObjectName("DialogPrimaryBtn")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        select_all = buttons.addButton("Select All", QDialogButtonBox.ButtonRole.ActionRole)
        select_all.clicked.connect(lambda: self._set_checked(Qt.CheckState.Checked))
        clear_all = buttons.addButton("Clear All", QDialogButtonBox.ButtonRole.ActionRole)
        clear_all.clicked.connect(lambda: self._set_checked(Qt.CheckState.Unchecked))
        self.files.itemChanged.connect(self._update_save)
        layout.addWidget(buttons)
        self._update_save()

    def _set_checked(self, state):
        self.files.blockSignals(True)
        for index in range(self.files.count()):
            self.files.item(index).setCheckState(state)
        self.files.blockSignals(False)
        self._update_save()

    def _update_save(self):
        self.save_button.setEnabled(bool(self.selected_indices()))

    def selected_indices(self):
        return [
            index + 1 for index in range(self.files.count())
            if self.files.item(index).checkState() == Qt.CheckState.Checked
        ]
