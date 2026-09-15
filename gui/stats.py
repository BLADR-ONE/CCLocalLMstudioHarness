"""A one-line summary of the proxy's per-request timing lines.

The proxy already emits one ``timing`` line per request; this widget counts
them so the console stays glanceable instead of a wall of numbers.
"""

import re

from PySide6.QtCore import Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

_OK = "ok"
_SEP = " · "

_LEG = re.compile(r"\bleg=(\S+)")
_OUTCOME = re.compile(r"\boutcome=(\S+)")
_STATUS = re.compile(r"\bstatus=(\S+)")
_CFB = re.compile(r"\bcfb=(\S+)")


class StatsBar(QWidget):
    """A one-line summary of the timing lines the proxy emits."""

    def __init__(self):
        super().__init__()
        self._total = 0
        self._local = 0
        self._anthropic = 0
        self._errors = 0
        self._last_cfb = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self._label = QLabel()
        self._reset_btn = QPushButton("Reset")
        self._reset_btn.clicked.connect(self.reset)
        layout.addWidget(self._label, 1)
        layout.addWidget(self._reset_btn)
        self._refresh()

    @Slot(float, str)
    def observe(self, ts, text):
        if not text.startswith("timing "):
            return
        try:
            leg = _LEG.search(text).group(1)
            outcome = _OUTCOME.search(text).group(1)
            status = _STATUS.search(text).group(1)
            cfb = _CFB.search(text).group(1)
        except Exception:
            return

        self._total += 1
        if leg == "local":
            self._local += 1
        elif leg == "anthropic":
            self._anthropic += 1

        status_bad = False
        try:
            status_bad = int(status) >= 400
        except (TypeError, ValueError):
            status_bad = False
        if outcome != _OK or status_bad:
            self._errors += 1

        try:
            self._last_cfb = float(cfb)
        except (TypeError, ValueError):
            pass  # a "-" leaves the previous value alone

        self._refresh()

    def reset(self):
        self._total = 0
        self._local = 0
        self._anthropic = 0
        self._errors = 0
        self._last_cfb = None
        self._refresh()

    def _refresh(self):
        if self._total == 0:
            self._label.setText("no requests yet")
            return
        parts = [
            "requests {}".format(self._total),
            "local {}".format(self._local),
            "anthropic {}".format(self._anthropic),
            "errors {}".format(self._errors),
        ]
        if self._last_cfb is not None:
            parts.append("last first-byte {} ms".format(round(self._last_cfb)))
        self._label.setText(_SEP.join(parts))
