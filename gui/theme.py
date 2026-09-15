"""Fusion + palette-role styling. No third-party theme dependency."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

# QSpinBox and QDoubleSpinBox are deliberately NOT styled: setting their box
# model risks breaking the up/down sub-control rendering, and Fusion already
# draws them acceptably.
STYLESHEET = """
QGroupBox {
    border: 1px solid palette(mid);
    border-radius: 6px;
    margin-top: 12px;
    padding: 12px;
    background: palette(window);
    color: palette(window-text);
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 4px;
    color: palette(window-text);
}
QPushButton {
    border: 1px solid palette(mid);
    border-radius: 4px;
    padding: 6px 12px;
    min-height: 18px;
    background: palette(button);
    color: palette(button-text);
}
QPushButton:hover:enabled {
    background: palette(midlight);
}
QPushButton:pressed:enabled {
    background: palette(dark);
}
QPushButton:disabled {
    color: palette(placeholder-text);
}
QLineEdit {
    border: 1px solid palette(mid);
    border-radius: 4px;
    padding: 4px 6px;
    background: palette(base);
    color: palette(text);
}
QLineEdit:focus {
    border: 1px solid palette(highlight);
}
QPlainTextEdit {
    border: 1px solid palette(mid);
    border-radius: 4px;
    background: palette(base);
    color: palette(text);
}
QMainWindow::separator {
    height: 8px;
    background: palette(window);
}
QDockWidget::title {
    background: palette(midlight);
    color: palette(window-text);
    padding: 5px 8px;
    border-top: 1px solid palette(mid);
    border-bottom: 1px solid palette(mid);
}
"""


def apply_theme(app):
    """Call once, before creating any widget."""
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)


# Deliberate fixed-colour exception: the semantic status colours must keep
# their meaning (green/amber/red) regardless of theme, so they are hex values
# chosen to be legible on both light and dark backgrounds.
_DOT_COLOURS = {
    "ok": "#3fb950",
    "warn": "#d29922",
    "bad": "#f85149",
    "idle": "#8b949e",
}


class StatusDot(QLabel):
    """A 10x10 coloured disc for a status row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(10, 10)
        self.set_state("idle")

    def set_state(self, state):
        colour = _DOT_COLOURS.get(state, _DOT_COLOURS["idle"])
        # No font-size here: Qt warns "Pixel size <= 0" on every repaint, and
        # setFixedSize already keeps the dot 10x10 with no text to lay out.
        self.setStyleSheet(
            "border-radius: 5px; background-color: %s;" % colour
        )
