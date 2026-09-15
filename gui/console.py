"""Read-only, filterable console for proxy log lines."""

import collections
import time

from PySide6.QtCore import Slot
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class ConsoleWidget(QWidget):
    MAX_LINES = 5000

    def __init__(self):
        super().__init__()

        self._lines = collections.deque(maxlen=self.MAX_LINES)

        toolbar = QHBoxLayout()
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter…")
        self._autoscroll = QCheckBox("Autoscroll")
        self._autoscroll.setChecked(True)
        self._copy = QPushButton("Copy")
        self._clear = QPushButton("Clear")
        toolbar.addWidget(self._filter)
        toolbar.addWidget(self._autoscroll)
        toolbar.addWidget(self._copy)
        toolbar.addWidget(self._clear)

        self._text = QPlainTextEdit()
        self._text.setReadOnly(True)
        self._text.setMaximumBlockCount(self.MAX_LINES)
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self._text.setFont(font)
        # The default size hint is generous enough that QMainWindow hands the
        # dock ~40% of the window. A small minimum lets the dock shrink; the
        # layout still gives it the leftover space when there is any.
        self._text.setMinimumHeight(72)

        layout = QVBoxLayout()
        layout.addLayout(toolbar)
        layout.addWidget(self._text)
        self.setLayout(layout)

        self._filter.textChanged.connect(self._rebuild)
        self._copy.clicked.connect(self._copy_text)
        self._clear.clicked.connect(self._clear_all)

    @Slot(float, str)
    def append_line(self, ts, text):
        formatted = "{}  {}".format(
            time.strftime("%H:%M:%S", time.localtime(ts)), text
        )
        self._lines.append(formatted)
        needle = self._filter.text().lower()
        if needle in formatted.lower():
            self._text.appendPlainText(formatted)
            if self._autoscroll.isChecked():
                self._text.moveCursor(self._text.textCursor().MoveOperation.End)

    def _rebuild(self):
        needle = self._filter.text().lower()
        matching = [line for line in self._lines if needle in line.lower()]
        self._text.setPlainText("\n".join(matching))
        if self._autoscroll.isChecked():
            self._text.moveCursor(self._text.textCursor().MoveOperation.End)

    def _copy_text(self):
        QGuiApplication.clipboard().setText(self._text.toPlainText())

    def _clear_all(self):
        self._lines.clear()
        self._text.setPlainText("")
