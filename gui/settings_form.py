"""Build a `Config` from user input without ever applying it.

The owning window decides when to call `set_config()`; this widget only
collects values. The two non-editable fields (`default_chars_per_token`,
`local_context_reply_floor`) are carried through untouched from the Config
that was last loaded, via `dataclasses.replace`.
"""

import dataclasses
from urllib.parse import urlsplit

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QLineEdit,
    QSpinBox,
    QWidget,
)


def _validate_url(raw, name, example):
    text = raw.strip().rstrip("/")
    if not text:
        raise ValueError(
            "{} must be a http:// or https:// URL, for example {}".format(name, example)
        )
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(
            "{} must be a http:// or https:// URL, for example {}".format(name, example)
        )
    return text


class SettingsForm(QWidget):
    """Editable form for the nine environment-variable-backed `Config` fields."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._loading = False
        self._loaded = None
        self._clamped_notes = []

        layout = QFormLayout()
        layout.setVerticalSpacing(10)
        layout.setHorizontalSpacing(12)
        layout.setContentsMargins(0, 0, 0, 0)

        # LM Studio URL
        self._lmstudio_base_url = QLineEdit()
        self._lmstudio_base_url.setToolTip(
            "Where local/ requests are sent."
        )
        self._lmstudio_base_url.textChanged.connect(self._emit_changed)
        layout.addRow("LM Studio URL", self._lmstudio_base_url)

        # Local model prefix
        self._local_model_prefix = QLineEdit()
        self._local_model_prefix.setToolTip(
            "The model-id prefix that selects LM Studio instead of Anthropic."
        )
        self._local_model_prefix.textChanged.connect(self._emit_changed)
        layout.addRow("Local model prefix", self._local_model_prefix)

        # Anthropic upstream
        self._anthropic_upstream_base_url = QLineEdit()
        self._anthropic_upstream_base_url.setToolTip(
            "Where everything else is sent."
        )
        self._anthropic_upstream_base_url.textChanged.connect(self._emit_changed)
        layout.addRow("Anthropic upstream", self._anthropic_upstream_base_url)

        # Proxy host
        self._proxy_host = QLineEdit()
        self._proxy_host.setToolTip("Where this proxy listens.")
        self._proxy_host.textChanged.connect(self._emit_changed)
        layout.addRow("Proxy host", self._proxy_host)

        # Proxy port
        self._proxy_port = QSpinBox()
        self._proxy_port.setRange(0, 65535)
        self._proxy_port.setToolTip(
            "Where this proxy listens. Port 0 lets the OS pick a free one."
        )
        self._proxy_port.valueChanged.connect(self._emit_changed)
        layout.addRow("Proxy port", self._proxy_port)

        # Strict local model check
        self._local_model_strict = QCheckBox()
        self._local_model_strict.setToolTip(
            "Refuse a local/ id LM Studio does not list, instead of forwarding it "
            "and hoping."
        )
        self._local_model_strict.toggled.connect(self._emit_changed)
        layout.addRow("Strict local model check", self._local_model_strict)

        # Context guard
        self._local_context_guard = QCheckBox()
        self._local_context_guard.setToolTip(
            "Refuse a local request that cannot fit the model's context, instead "
            "of letting LM Studio silently truncate it."
        )
        self._local_context_guard.toggled.connect(self._emit_changed)
        layout.addRow("Context guard", self._local_context_guard)

        # Assumed context tokens
        self._local_context_tokens = QSpinBox()
        self._local_context_tokens.setRange(0, 2_147_483_647)
        self._local_context_tokens.setSpecialValueText("0 — don't guess")
        self._local_context_tokens.setToolTip(
            "Context to assume when LM Studio cannot report it; 0 means skip "
            "that check."
        )
        self._local_context_tokens.valueChanged.connect(self._emit_changed)
        layout.addRow("Assumed context tokens", self._local_context_tokens)

        # Context margin
        self._local_context_margin = QDoubleSpinBox()
        self._local_context_margin.setRange(0.01, 1.00)
        self._local_context_margin.setDecimals(2)
        self._local_context_margin.setSingleStep(0.01)
        self._local_context_margin.setToolTip(
            "Headroom left for estimation error and the chat template's own "
            "overhead."
        )
        self._local_context_margin.valueChanged.connect(self._emit_changed)
        layout.addRow("Context margin", self._local_context_margin)

        for w in (
            self._lmstudio_base_url,
            self._local_model_prefix,
            self._anthropic_upstream_base_url,
            self._proxy_host,
        ):
            w.setMaximumWidth(420)
        for w in (
            self._proxy_port,
            self._local_context_tokens,
        ):
            w.setMaximumWidth(160)
        self._local_context_margin.setMaximumWidth(160)
        for w in (
            self._local_model_strict,
            self._local_context_guard,
        ):
            w.setMinimumHeight(24)

        self.setLayout(layout)

    def load(self, cfg):
        """Populate all widgets from `cfg` without emitting `changed`."""
        self._loaded = cfg
        self._clamped_notes = []
        self._loading = True
        self._lmstudio_base_url.setText(cfg.lmstudio_base_url)
        self._local_model_prefix.setText(cfg.local_model_prefix)
        self._anthropic_upstream_base_url.setText(cfg.anthropic_upstream_base_url)
        self._proxy_host.setText(cfg.proxy_host)
        self._proxy_port.setValue(cfg.proxy_port)
        self._local_model_strict.setChecked(cfg.local_model_strict)
        self._local_context_guard.setChecked(cfg.local_context_guard)
        self._local_context_tokens.setValue(cfg.local_context_tokens)
        self._local_context_margin.setValue(cfg.local_context_margin)
        self._loading = False

        # Spin boxes clamp silently: report anything a widget could not
        # represent exactly, so a clamp is loud instead of a silent config
        # rewrite on Apply.
        self._note_if_clamped(
            "Proxy port",
            self._proxy_port.value(),
            cfg.proxy_port,
            0,
            65535,
        )
        self._note_if_clamped(
            "Assumed context tokens",
            self._local_context_tokens.value(),
            cfg.local_context_tokens,
            0,
            2_147_483_647,
        )
        self._note_if_clamped(
            "Context margin",
            self._local_context_margin.value(),
            cfg.local_context_margin,
            0.01,
            1.00,
        )

    def _note_if_clamped(self, label, shown, passed, lo, hi):
        if abs(shown - passed) > 1e-9:
            self._clamped_notes.append(
                "{} {} is outside the allowed range {}\u2013{} and was shown as {}.".format(
                    label, passed, lo, hi, shown
                )
            )

    def clamped_notes(self):
        """Notes about values the widgets could not represent exactly.

        A clamp silently rewrites a live setting -- values() would report the
        clamped number as current, and applying it would change the running
        config to something the user never chose. The window shows these so
        that cannot happen quietly.
        """
        return list(self._clamped_notes)

    def values(self):
        """Read the widgets, validate, and return a new `Config`.

        The two non-editable fields are carried through from `self._loaded`.
        """
        if self._loaded is None:
            raise ValueError("Call load() before reading values.")
        lmstudio_url = _validate_url(
            self._lmstudio_base_url.text(),
            "LM Studio URL",
            "http://127.0.0.1:1234",
        )
        upstream_url = _validate_url(
            self._anthropic_upstream_base_url.text(),
            "Anthropic upstream",
            "https://api.anthropic.com",
        )
        prefix = self._local_model_prefix.text().strip()
        if not prefix:
            raise ValueError(
                "The local model prefix cannot be empty — an empty prefix would "
                "route every model to LM Studio."
            )
        host = self._proxy_host.text().strip()
        if not host:
            raise ValueError("Proxy host cannot be empty.")

        return dataclasses.replace(
            self._loaded,
            lmstudio_base_url=lmstudio_url,
            local_model_prefix=prefix,
            anthropic_upstream_base_url=upstream_url,
            proxy_host=host,
            proxy_port=self._proxy_port.value(),
            local_model_strict=self._local_model_strict.isChecked(),
            local_context_guard=self._local_context_guard.isChecked(),
            local_context_tokens=self._local_context_tokens.value(),
            local_context_margin=self._local_context_margin.value(),
        )

    def _emit_changed(self, *_args):
        if not self._loading:
            self.changed.emit()
