"""Entry point for the LM Studio Proxy GUI.

`python3 -m gui.app` from the repo root.
"""

import sys

import urllib3

from PySide6.QtWidgets import QApplication, QMessageBox

from .main_window import MainWindow
from .theme import apply_theme


def main():
    app = QApplication(sys.argv)
    apply_theme(app)

    if int(urllib3.__version__.split(".")[0]) < 2:
        QMessageBox.critical(
            None,
            "Incompatible urllib3",
            "urllib3 >= 2 is required: the streaming relay uses raw.read1(), "
            "which is only correct on urllib3 2. Upgrade with "
            "`pip install -U 'urllib3>=2'` and try again.",
        )
        return 1

    app.setApplicationName("LM Studio Proxy")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
