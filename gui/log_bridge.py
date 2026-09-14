"""Bridge proxy log lines onto the GUI thread via a Qt signal.

The proxy invokes its log sinks from worker threads, never the GUI thread.
Emitting a Qt signal is the supported way to hand data across that boundary:
a queued connection delivers the signal on the receiver's thread, so no
widget is ever touched from a server thread.
"""

from PySide6.QtCore import QObject, Signal

from lmstudio_proxy import add_log_sink, remove_log_sink


class LogBridge(QObject):
    line = Signal(float, str)

    def __init__(self):
        super().__init__()
        self._attached = False

    def attach(self):
        if not self._attached:
            add_log_sink(self._sink)
            self._attached = True

    def detach(self):
        if self._attached:
            remove_log_sink(self._sink)
            self._attached = False

    def _sink(self, ts, text):
        self.line.emit(ts, text)
