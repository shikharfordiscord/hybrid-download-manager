"""Short, interruptible transitions driven by Qt's shared animation clock."""
from PyQt6.QtCore import QEasingCurve, QVariantAnimation
from PyQt6.QtWidgets import QApplication, QDialog, QFrame, QGraphicsOpacityEffect, QTabWidget


def duration(ms):
    hints = QApplication.styleHints()
    accessibility = getattr(hints, "accessibility", lambda: None)()
    if accessibility is not None:
        preference = accessibility.motionPreference()
        if preference.name == "ReducedMotion":
            return 0
    return ms


class Transition(QVariantAnimation):
    def __init__(self, parent, update):
        super().__init__(parent)
        self.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.valueChanged.connect(update)

    def play(self, start, end, ms):
        self.stop()
        # Reuse one animation per control, including when direction changes.
        self.blockSignals(True)
        self.setDuration(duration(ms) if start != end else 0)
        self.setStartValue(start)
        self.setEndValue(end)
        self.setCurrentTime(0)
        self.blockSignals(False)
        if not self.duration():
            self.valueChanged.emit(end)
            self.finished.emit()
            return
        self.start()


class MotionDialog(QDialog):
    """Fade the native window surface without repainting the dialog contents."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._result = None
        self._fade = Transition(self, self.setWindowOpacity)
        self._fade.finished.connect(self._finish)

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous():
            self._result = None
            self.setWindowOpacity(.82)
            self._fade.play(.82, 1., 100)

    def done(self, result):
        if not self.isVisible() or not duration(65):
            super().done(result)
        elif self._result is None:
            self._result = result
            self._fade.play(self.windowOpacity(), 0., 65)

    def _finish(self):
        if self._result is not None:
            super().done(self._result)


class NoticePanel(QFrame):
    def __init__(self):
        super().__init__()
        self._height = Transition(self, self.setMaximumHeight)
        self._height.finished.connect(self._finish)
        self._open = False
        self._maximum = self.maximumHeight()

    def reveal(self, visible):
        if visible == self._open:
            return
        self._open = visible
        start = self.height() if self.isVisible() else 0
        self.setMaximumHeight(start)
        self.show()
        self._height.play(start, self.sizeHint().height() if visible else 0, 100)

    def _finish(self):
        if not self._open:
            self.hide()
        self.setMaximumHeight(self._maximum)

class MotionTabs(QTabWidget):
    """Fade just the incoming page. Remove the effect before normal updates."""

    def __init__(self):
        super().__init__()
        self._page = None
        self._fade = Transition(self, self._opacity)
        self._fade.finished.connect(self._clear_effect)
        self.currentChanged.connect(self._change_page)

    def _change_page(self, index):
        self._fade.stop()
        self._clear_effect()
        if index < 0 or not self.isVisible() or not duration(90):
            return
        page = self.widget(index)
        if page is None:
            return
        self._page = page
        effect = QGraphicsOpacityEffect(page)
        effect.setOpacity(.72)
        page.setGraphicsEffect(effect)
        self._fade.play(.72, 1., 90)

    def _opacity(self, value):
        if self._page is not None:
            effect = self._page.graphicsEffect()
            if isinstance(effect, QGraphicsOpacityEffect):
                effect.setOpacity(value)

    def _clear_effect(self):
        if self._page is not None:
            self._page.setGraphicsEffect(None)
            self._page = None
