"""Keeps windows inside the screen, e.g. a 1080p laptop at 150% has only 1280x680."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QMainWindow, QScrollArea, QVBoxLayout, QWidget

_FRAME_W, _FRAME_H = 16, 40   # window border and title bar, unknown before it is shown


def fit_to_screen(win: QWidget) -> None:
    """Call right before show(): shrink *win* to the screen, scrolling if it can't shrink."""
    if win.isVisible() or win.isMaximized():
        return
    area = win.screen().availableGeometry()
    width, height = area.width() - _FRAME_W, area.height() - _FRAME_H
    win.ensurePolished()
    need = win.minimumSizeHint().expandedTo(win.minimumSize())
    if need.height() > height and not isinstance(win, QMainWindow) and win.layout() is not None:
        _make_scrollable(win)
        win.resize(win.width() + 24, height)   # 24: room for the scroll bar
    win.resize(min(win.width(), width), min(win.height(), height))
    if win.testAttribute(Qt.WidgetAttribute.WA_Moved):   # shown before: may hang off an edge
        x = max(area.left(), min(win.x(), area.right() - win.width() - _FRAME_W))
        y = max(area.top(), min(win.y(), area.bottom() - win.height() - _FRAME_H))
        if (x, y) != (win.x(), win.y()):
            win.move(x, y)


def _make_scrollable(win: QWidget) -> None:
    content = QWidget()
    content.setLayout(win.layout())   # takes the widgets along
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setWidget(content)
    outer = QVBoxLayout(win)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.addWidget(scroll)
    outer.activate()   # drops the old minimum size
