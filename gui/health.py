"""Poll LM Studio's real loaded-model state for a GUI health widget.

`_probe` runs on the poll thread. `status` is a Qt signal precisely so the
result crosses to the GUI thread safely — the same reason `gui/log_bridge.py`
exists.
"""

import threading
import time

import requests
from PySide6.QtCore import QObject, Signal

from lmstudio_proxy import get_config

_session = requests.Session()
_session.trust_env = False  # loopback: an exported HTTPS_PROXY must not be consulted


def _short_error(exc):
    """A few words for the status header. The full text stays in `error`."""
    # ConnectTimeout subclasses both ConnectionError and Timeout, so the
    # timeout check must come first or a connect timeout would be reported
    # as "Not running".
    if isinstance(
        exc, (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout)
    ):
        return "Timed out"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "Not running"
    if isinstance(exc, (requests.exceptions.JSONDecodeError, ValueError)):
        return "Bad response"
    return "Unreachable"


class HealthPoller(QObject):
    """Poll LM Studio and emit `{"reachable", "loaded", "error", "at"}` dicts.

    Reads `/api/v0/models`, never `/v1/models`: the latter lists every
    downloaded model with no state field, so it reports models as loaded when
    they are not.
    """

    status = Signal(dict)

    def __init__(self, interval_ms=5000, parent=None):
        super().__init__(parent)
        self._interval_s = interval_ms / 1000.0
        self._thread = None
        self._stopping = False
        self._wake = threading.Event()

    def start(self):
        """Spawn the poll thread. Idempotent while running."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._wake.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self, timeout=1.0):
        """Ask the poll loop to exit. Returns True if the thread actually
        exited within `timeout`.

        The thread is a daemon and its emit is guarded, so a straggler that
        outlives this call is harmless and cannot block interpreter exit --
        which is why the default timeout is short: closeEvent runs this on
        the GUI thread, and a long join there freezes the window.
        """
        if self._thread is None:
            return True
        self._stopping = True
        self._wake.set()
        self._thread.join(timeout)
        if self._thread.is_alive():
            return False
        self._thread = None
        return True

    def poll_now(self):
        """Wake the loop so it probes immediately."""
        self._wake.set()

    def _loop(self):
        while not self._stopping:
            result = self._probe()
            if self._stopping:
                break
            try:
                # The owning QObject may already be destroyed: this thread can
                # outlive the window when a probe is still in flight. Qt raises
                # RuntimeError("Signal source has been deleted") for that, and
                # continuing to call into a deleted object risks a segfault.
                self.status.emit(result)
            except RuntimeError:
                break
            self._wake.wait(self._interval_s)
            self._wake.clear()

    def _probe(self):
        cfg = get_config()
        url = cfg.lmstudio_base_url.rstrip("/") + "/api/v0/models"
        try:
            resp = _session.get(url, timeout=3)
            if resp.status_code != 200:
                return {
                    "reachable": False,
                    "loaded": [],
                    "error": "HTTP " + str(resp.status_code),
                    "short_error": "HTTP " + str(resp.status_code),
                    "at": time.time(),
                }
            data = resp.json()
        except Exception as exc:  # unreachable LM Studio is the normal case to display
            return {
                "reachable": False,
                "loaded": [],
                "error": str(exc)[:200],
                "short_error": _short_error(exc),
                "at": time.time(),
            }
        loaded = [
            {"id": entry.get("id"), "context": entry.get("loaded_context_length")}
            for entry in data.get("data", [])
            if isinstance(entry, dict) and entry.get("state") == "loaded"
        ]
        return {
            "reachable": True,
            "loaded": loaded,
            "error": None,
            "short_error": None,
            "at": time.time(),
        }
