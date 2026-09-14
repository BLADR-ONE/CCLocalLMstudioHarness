"""The main window: status header, start/stop controls, settings, console.

The window never applies settings itself — `SettingsForm.values()` only
collects them. Start applies them via `set_config()`; Apply & Restart is for
changing them while the proxy is already running.
"""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDockWidget,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lmstudio_proxy import ProxyServer, get_config, set_config

from .console import ConsoleWidget
from .health import HealthPoller
from .log_bridge import LogBridge
from .override import api_key_helper, blocking_credentials, read_override
from .settings_form import SettingsForm


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LM Studio Proxy")
        self.resize(900, 700)

        self._server = None
        self._dirty = False
        self._last_health = None

        central = QWidget()
        outer = QVBoxLayout(central)

        # --- Status group ---
        status_box = QGroupBox("Status")
        status_form = QFormLayout(status_box)
        self._proxy_label = QLabel()
        self._lmstudio_label = QLabel()
        self._claude_label = QLabel()
        status_form.addRow("Proxy", self._proxy_label)
        status_form.addRow("LM Studio", self._lmstudio_label)
        status_form.addRow("Claude Code", self._claude_label)
        outer.addWidget(status_box)

        # --- Controls row ---
        controls = QHBoxLayout()
        self._start_btn = QPushButton("Start")
        self._start_btn.clicked.connect(self._on_start_or_stop)
        self._apply_btn = QPushButton("Apply & Restart")
        self._apply_btn.clicked.connect(self._on_apply_restart)
        self._wizard_btn = QPushButton("Setup wizard…")
        self._wizard_btn.setEnabled(False)
        self._wizard_btn.setToolTip("Coming in the next phase.")
        controls.addWidget(self._start_btn)
        controls.addWidget(self._apply_btn)
        controls.addWidget(self._wizard_btn)
        controls.addStretch()
        outer.addLayout(controls)

        # --- Dirty-state label ---
        self._dirty_label = QLabel(
            'Settings changed — press "Apply & Restart" for them to take effect.'
        )
        self._dirty_label.hide()
        outer.addWidget(self._dirty_label)

        # --- Settings group ---
        self._form = SettingsForm()
        settings_box = QGroupBox("Settings")
        settings_layout = QVBoxLayout(settings_box)
        settings_layout.addWidget(self._form)
        outer.addWidget(settings_box)

        self.setCentralWidget(central)

        # --- Console dock ---
        self._console = ConsoleWidget()
        dock = QDockWidget("Console", self)
        dock.setWidget(self._console)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)

        # --- Wiring ---
        # Load the form before connecting `changed` so populating it does not
        # mark the window dirty.
        self._form.load(get_config())
        notes = self._form.clamped_notes()
        if notes:
            # Deferred: a modal from __init__ would block before the window is
            # on screen. 0 ms means "first turn of the event loop".
            QTimer.singleShot(0, lambda: QMessageBox.warning(
                self, "Setting out of range",
                "The proxy is running with values this form cannot show exactly:\n\n"
                + "\n".join(notes)
                + "\n\nApplying the settings will change them to the shown values.",
            ))
        self._form.changed.connect(self._on_form_changed)

        self._bridge = LogBridge()
        self._bridge.line.connect(self._console.append_line)
        self._bridge.attach()

        self._health = HealthPoller(parent=self)
        self._health.status.connect(self._on_health)
        self._health.start()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start(2000)

        self._refresh_status()

    # ---------------------------------------------------------------- status

    def _proxy_url(self):
        if self._server is not None:
            host, port = self._server.address
            return "http://{}:{}".format(host, port)
        return None

    def _refresh_status(self):
        if self._server is not None:
            host, port = self._server.address
            self._proxy_label.setText("Running on http://{}:{}".format(host, port))
        else:
            self._proxy_label.setText("Stopped")

        health = self._last_health
        if health is None:
            self._lmstudio_label.setText("Checking…")
        elif not health.get("reachable"):
            self._lmstudio_label.setText(
                "Unreachable — {}".format(health.get("error") or "unknown error")
            )
        else:
            loaded = health.get("loaded") or []
            if not loaded:
                self._lmstudio_label.setText("Reachable — no model loaded")
            else:
                parts = []
                for m in loaded:
                    ctx = m.get("context")
                    if ctx is None:
                        parts.append(m.get("id") or "?")
                    else:
                        parts.append("{} ({} ctx)".format(m.get("id") or "?", ctx))
                self._lmstudio_label.setText("Reachable — " + ", ".join(parts))

        override = read_override()
        if override is None:
            text = "Not overridden — Claude Code is talking to Anthropic directly"
        else:
            url = self._proxy_url()
            if url is not None and override == url:
                text = "Pointed at this proxy ({})".format(url)
            else:
                text = "Pointed at {} — not this proxy".format(override)
        reasons = ["{} is set".format(name) for name in blocking_credentials()]
        if api_key_helper() is not None:
            reasons.append("apiKeyHelper is configured in settings.json")
        if reasons:
            text += (
                " — WARNING: {} — this bills per token instead of using your subscription"
            ).format(", ".join(reasons))
        self._claude_label.setText(text)

        self._update_control_state()

    def _on_health(self, health):
        self._last_health = health
        self._refresh_status()

    # -------------------------------------------------------------- controls

    def _update_control_state(self):
        self._start_btn.setText("Stop" if self._server is not None else "Start")
        self._apply_btn.setEnabled(self._server is not None and self._dirty)
        self._dirty_label.setVisible(self._server is not None and self._dirty)

    def _on_form_changed(self):
        self._dirty = True
        self._update_control_state()

    def _on_start_or_stop(self):
        if self._server is not None:
            self._stop()
        else:
            self._start()

    def _start(self):
        try:
            cfg = self._form.values()
        except ValueError as e:
            QMessageBox.warning(self, "Invalid setting", str(e))
            return
        set_config(cfg)
        try:
            self._server = ProxyServer(cfg.proxy_host, cfg.proxy_port)
        except OSError as e:
            QMessageBox.critical(
                self, "Cannot start", "Could not bind {}:{} — {}".format(
                    cfg.proxy_host, cfg.proxy_port, e
                )
            )
            self._server = None
            return
        self._server.start()
        self._dirty = False
        self._refresh_status()
        self._health.poll_now()

    def _stop(self):
        self._server.stop()
        # A stopped ProxyServer is spent: start() on it would raise, so drop
        # the reference and build a fresh one next time.
        self._server = None
        self._refresh_status()
        self._health.poll_now()

    def _on_apply_restart(self):
        # Validate before stopping: _start() bails on a bad setting, so
        # stopping first would leave the proxy down because of a typo.
        try:
            self._form.values()
        except ValueError as e:
            QMessageBox.warning(self, "Invalid setting", str(e))
            return
        self._stop()
        self._start()

    # ------------------------------------------------------------------- close

    def closeEvent(self, event):
        # daemon_threads is inherited True from ThreadingHTTPServer, so stopping
        # the proxy during an active streamed response cuts that response off
        # abruptly. Intended: a user closing the window wants the proxy down.
        self._health.stop()
        self._bridge.detach()
        if self._server is not None:
            self._server.stop()
            self._server = None
        super().closeEvent(event)
