"""Application entry point."""

from __future__ import annotations

import sys
from pathlib import Path
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QApplication

from .ui.main_window import MainWindow
from .ui.theme import apply_theme, get_saved_theme, snapshot_system_theme


def _load_app_icon() -> QIcon:
    pkg_dir = Path(__file__).resolve().parent
    for candidate in (
        pkg_dir / "assets" / "arch-pkg-manager.svg",
        pkg_dir.parent / "assets" / "arch-pkg-manager.svg",
    ):
        if candidate.is_file():
            return QIcon.fromTheme("arch-pkg-manager", QIcon(str(candidate)))
    return QIcon.fromTheme("arch-pkg-manager")


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Arch Package Manager")
    QGuiApplication.setDesktopFileName("arch-pkg-manager")
    snapshot_system_theme(app)
    apply_theme(app, get_saved_theme())
    icon = _load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    win = MainWindow()
    if not icon.isNull():
        win.setWindowIcon(icon)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
