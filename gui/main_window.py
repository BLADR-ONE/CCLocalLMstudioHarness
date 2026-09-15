"""The main window: status header, start/stop controls, settings, console.

The window never applies settings itself — `SettingsForm.values()` only
collects them. Start applies them via `set_config()`; Apply & Restart is for
changing them while the proxy is already running.
"""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDockWidget,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import lmstudio_proxy
from lmstudio_proxy import ProxyServer, get_config, set_config

from .settings_store import load_settings, save_settings, settings_path

from .console import ConsoleWidget
from .health import HealthPoller
from .log_bridge import LogBridge
from .override import (
    CLAUDE_SETTINGS_PATH,
    OverrideError,
    api_key_helper,
    blocking_credentials,
    read_override,
    write_override,
)
from .settings_form import SettingsForm
from .stats import StatsBar
from .theme import StatusDot


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LM Studio Proxy")
        self.setMinimumSize(560, 400)

        self._server = None
        self._dirty = False
        self._last_health = None

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        # --- Status group ---
        status_box = QGroupBox("Status")
        status_form = QFormLayout(status_box)
        status_form.setVerticalSpacing(8)
        status_form.setHorizontalSpacing(12)
        status_form.setContentsMargins(12, 6, 12, 12)
        self._proxy_label = QLabel()
        self._lmstudio_label = QLabel()
        self._claude_label = QLabel()
        # These carry a URL plus a sentence, and the billing warning is the
        # longest of them. Wrap rather than clip: an unreadable warning about
        # per-token billing is the same as no warning.
        for _label in (self._proxy_label, self._lmstudio_label, self._claude_label):
            _label.setWordWrap(True)

        def _status_row(label_widget, dot):
            row = QWidget()
            lay = QHBoxLayout(row)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(8)
            lay.addWidget(dot)
            lay.addWidget(label_widget, 1)
            return row

        self._proxy_dot = StatusDot()
        self._lmstudio_dot = StatusDot()
        self._claude_dot = StatusDot()
        status_form.addRow("Proxy", _status_row(self._proxy_label, self._proxy_dot))
        status_form.addRow("LM Studio", _status_row(self._lmstudio_label, self._lmstudio_dot))
        status_form.addRow("Claude Code", _status_row(self._claude_label, self._claude_dot))
        outer.addWidget(status_box)

        # --- Controls row ---
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self._start_btn = QPushButton("Start")
        self._start_btn.clicked.connect(self._on_start_or_stop)
        self._apply_btn = QPushButton("Apply && Restart")
        self._apply_btn.clicked.connect(self._on_apply_restart)
        controls.addWidget(self._start_btn)
        controls.addWidget(self._apply_btn)
        controls.addStretch()
        outer.addLayout(controls)

        # --- Claude Code connection switch ---
        switch_box = QGroupBox("Claude Code connection")
        switch_layout = QVBoxLayout(switch_box)
        switch_layout.setContentsMargins(12, 6, 12, 12)
        switch_layout.setSpacing(6)
        self._switch_btn = QPushButton()
        self._switch_btn.setMinimumHeight(34)
        self._switch_btn.clicked.connect(self._on_toggle_override)
        self._switch_note = QLabel(
            "Claude Code reads settings when it starts. Restart any running "
            "session for a change here to take effect."
        )
        self._switch_note.setWordWrap(True)
        self._switch_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._switch_result = QLabel("")
        self._switch_result.setWordWrap(True)
        self._switch_result.setAlignment(Qt.AlignmentFlag.AlignCenter)
        switch_layout.addWidget(self._switch_btn)
        switch_layout.addWidget(self._switch_note)
        switch_layout.addWidget(self._switch_result)
        outer.addWidget(switch_box)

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
        settings_layout.setContentsMargins(12, 6, 12, 12)
        settings_layout.addWidget(self._form)
        outer.addWidget(settings_box)
        outer.addStretch(1)

        # A scroll area, so a short window scrolls instead of compressing the
        # groups into unreadable slivers. widgetResizable lets the content keep
        # the full width and only scroll vertically.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(central)
        self.setCentralWidget(scroll)

        # --- Console dock ---
        self._console = ConsoleWidget()
        self._stats = StatsBar()
        dock = QDockWidget("Console", self)
        dock_body = QWidget()
        dock_layout = QVBoxLayout(dock_body)
        dock_layout.setContentsMargins(8, 6, 8, 8)
        dock_layout.setSpacing(6)
        # A drag handle for the drawer. The separator above is deliberately
        # muted, so this pill is what signals the dock can be resized.
        pill_row = QHBoxLayout()
        pill_row.addStretch(1)
        pill = QFrame()
        pill.setFixedSize(36, 4)
        pill.setStyleSheet("border-radius: 2px; background-color: palette(mid);")
        pill_row.addWidget(pill)
        pill_row.addStretch(1)
        dock_layout.addLayout(pill_row)
        self._stats.setToolTip(
            "Summary of the proxy's per-request timing lines: totals, the "
            "local/Anthropic split, errors, and the last time to first byte."
        )
        dock_layout.addWidget(self._stats)
        dock_layout.addWidget(self._console, 1)
        dock.setWidget(dock_body)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        # Qt sizes a dock from its contents' hint, which the console's text
        # area inflates. Ask for a specific starting height instead; the user
        # can still drag the splitter.
        self.resizeDocks([dock], [260], Qt.Orientation.Vertical)

        # --- Wiring ---
        # Load the form before connecting `changed` so populating it does not
        # mark the window dirty.
        self._form.load(load_settings(get_config()))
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
        self._bridge.line.connect(self._stats.observe)
        self._bridge.attach()
        self._log("GUI ready -- settings from {}".format(settings_path()))

        self._health = HealthPoller(parent=self)
        self._health.status.connect(self._on_health)
        self._health.start()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start(2000)

        self._refresh_status()
        # Size only once the status rows hold real text: measuring before that
        # sizes the window for empty labels.
        self._size_to_content(dock_height=260)

    def _size_to_content(self, dock_height):
        """Open large enough that the settings need no scrollbar.

        The scroll area exists for a window the user has shrunk, not for the
        first paint. Ask the content how tall it wants to be, add the dock and
        the chrome, and clamp to the screen so this never opens off-display.
        """
        scroll = self.centralWidget()
        content = scroll.widget()
        content.adjustSize()
        hint = content.sizeHint()
        # The hint under-reports: elided status text (a long URL plus a
        # sentence) fits the layout at a width where it is unreadable.
        width = max(900, hint.width() + scroll.verticalScrollBar().sizeHint().width() + 8)
        height = hint.height() + dock_height + 60
        screen = self.screen() or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        self.resize(
            min(width, int(avail.width() * 0.92)),
            min(height, int(avail.height() * 0.92)),
        )

    # ------------------------------------------------------------------- log

    def _log(self, text):
        # Goes through the proxy's own logger so the line reaches stderr and
        # every sink identically, exactly as the CLI banner does. `_log` is
        # private, but the module offers no public emit API and the console
        # subscribes through the documented add_log_sink().
        lmstudio_proxy._log("%s", text)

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
            text = "Checking…"
            tip = ""
        elif not health.get("reachable"):
            # Full error goes to the tooltip; the header stays short.
            text = health.get("short_error") or "Unreachable"
            tip = health.get("error") or ""
        else:
            tip = ""
            loaded = health.get("loaded") or []
            if not loaded:
                text = "Reachable — no model loaded"
            else:
                parts = []
                for m in loaded:
                    ctx = m.get("context")
                    if ctx is None:
                        parts.append(m.get("id") or "?")
                    else:
                        parts.append("{} ({} ctx)".format(m.get("id") or "?", ctx))
                text = "Reachable — " + ", ".join(parts)
        self._lmstudio_label.setText(text)
        self._lmstudio_label.setToolTip(tip)

        override = read_override()
        url = self._proxy_url()
        if override is None:
            text = "Not overridden — Claude Code is talking to Anthropic directly"
        elif self._override_matches_proxy():
            if url is not None:
                text = "Pointed at this proxy ({})".format(override)
            else:
                text = "Pointed at this app ({}) — but the proxy is not running".format(override)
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

        self._proxy_dot.set_state("ok" if self._server is not None else "idle")
        if health is None:
            self._lmstudio_dot.set_state("idle")
        elif not health.get("reachable"):
            self._lmstudio_dot.set_state("bad")
        elif not (health.get("loaded") or []):
            self._lmstudio_dot.set_state("warn")
        else:
            self._lmstudio_dot.set_state("ok")
        if reasons:
            self._claude_dot.set_state("bad")
        elif override is not None and url is not None and self._override_matches_proxy():
            self._claude_dot.set_state("ok")
        else:
            self._claude_dot.set_state("warn")

        self._update_control_state()

    def _on_health(self, health):
        self._last_health = health
        self._refresh_status()

    # -------------------------------------------------------------- controls

    def _override_matches_proxy(self):
        """True when settings.json points at the address this app would serve."""
        override = read_override()
        if override is None:
            return False
        if self._server is not None:
            return override == self._proxy_url()
        try:
            values = self._form.values()
        except ValueError:
            return False
        return override == "http://{}:{}".format(
            values.proxy_host, values.proxy_port
        )

    def _update_control_state(self):
        self._start_btn.setText("Stop" if self._server is not None else "Start")
        self._apply_btn.setEnabled(self._server is not None and self._dirty)
        self._dirty_label.setVisible(self._server is not None and self._dirty)
        if self._override_matches_proxy():
            self._switch_btn.setText(
                "Disconnect — send Claude Code straight to Anthropic"
            )
        else:
            self._switch_btn.setText("Connect Claude Code to this proxy")
        self._switch_note.setText(
            "Claude Code reads settings when it starts. Restart any running "
            "session for a change here to take effect."
        )

    def _on_toggle_override(self):
        url = None
        if not self._override_matches_proxy():
            reasons = ["{} is set".format(name) for name in blocking_credentials()]
            helper = api_key_helper()
            if helper is not None:
                reasons.append("apiKeyHelper is configured in settings.json")
            if reasons:
                QMessageBox.critical(
                    self,
                    "Refusing to connect",
                    "{}\n\nA billing credential makes Claude Code pay per token "
                    "regardless of where it is pointed, so connecting it to the "
                    "proxy would not save anything. Remove it first.".format(
                        ", ".join(reasons)
                    ),
                )
                return
            try:
                values = self._form.values()
            except ValueError as e:
                QMessageBox.warning(self, "Invalid setting", str(e))
                return
            if values.proxy_port == 0:
                QMessageBox.warning(
                    self,
                    "Invalid setting",
                    "Port 0 picks a random port each start; it cannot be written "
                    "into settings.json. Set an explicit port first.",
                )
                return
            url = "http://{}:{}".format(values.proxy_host, values.proxy_port)
            answer = QMessageBox.question(
                self,
                "Connect Claude Code?",
                "This writes env.ANTHROPIC_BASE_URL = {} into {}.\n\n"
                "A timestamped backup of the file is written first.".format(
                    url, CLAUDE_SETTINGS_PATH
                ),
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        else:
            answer = QMessageBox.question(
                self,
                "Disconnect Claude Code?",
                "This removes env.ANTHROPIC_BASE_URL from {}, sending Claude "
                "Code straight to Anthropic.\n\nA timestamped backup of the "
                "file is written first.".format(CLAUDE_SETTINGS_PATH),
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            backup = write_override(
                None if self._override_matches_proxy() else url
            )
        except OverrideError as e:
            QMessageBox.critical(self, "Could not update settings", str(e))
            return
        if backup is not None:
            self._switch_result.setText("Backup: {}".format(backup))
        else:
            self._switch_result.setText(
                "No previous settings file; a new one was created."
            )
        self._refresh_status()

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
        host, port = self._server.address
        self._log("listening on http://{}:{}".format(host, port))
        self._log(
            '"{}..." -> {} (LM Studio >= 0.4.1)'.format(
                cfg.local_model_prefix, cfg.lmstudio_base_url
            )
        )
        self._log("everything else -> {}".format(cfg.anthropic_upstream_base_url))
        if not save_settings(cfg):
            self._log("could not save settings to {}".format(settings_path()))
        self._dirty = False
        self._refresh_status()
        self._health.poll_now()

    def _stop(self):
        # Idempotent, like ProxyServer.stop(): calling stop on something already
        # stopped is not an error, and teardown paths call it unconditionally.
        if self._server is None:
            return
        self._server.stop()
        # A stopped ProxyServer is spent: start() on it would raise, so drop
        # the reference and build a fresh one next time.
        self._server = None
        self._log("stopped")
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
