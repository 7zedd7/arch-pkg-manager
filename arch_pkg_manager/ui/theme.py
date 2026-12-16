"""In-app theme switcher (System / Dark / Light) with QSettings persistence."""

from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

THEME_MODES = ("System", "Dark", "Light")
_SETTINGS_ORG = "arch-pkg-manager"
_SETTINGS_APP = "arch-pkg-manager"

_SYSTEM_PALETTE: QPalette | None = None
_SYSTEM_STYLE: str = ""


def snapshot_system_theme(app: QApplication) -> None:
    """Capture the startup system palette and style before any override."""
    global _SYSTEM_PALETTE, _SYSTEM_STYLE
    _SYSTEM_PALETTE = QPalette(app.palette())
    _SYSTEM_STYLE = app.style().objectName() if app.style() else ""


def get_saved_theme() -> str:
    val = str(QSettings(_SETTINGS_ORG, _SETTINGS_APP).value("theme", "System"))
    return val if val in THEME_MODES else "System"


def save_theme(mode: str) -> None:
    if mode in THEME_MODES:
        QSettings(_SETTINGS_ORG, _SETTINGS_APP).setValue("theme", mode)


def make_dark_palette() -> QPalette:
    """Breeze-inspired dark QPalette."""
    p = QPalette()
    p.setColor(QPalette.ColorRole.Window, QColor("#1b1e20"))
    p.setColor(QPalette.ColorRole.WindowText, QColor("#eff0f1"))
    p.setColor(QPalette.ColorRole.Base, QColor("#141618"))
    p.setColor(QPalette.ColorRole.AlternateBase, QColor("#1e2226"))
    p.setColor(QPalette.ColorRole.Text, QColor("#eff0f1"))
    p.setColor(QPalette.ColorRole.Button, QColor("#2a2e32"))
    p.setColor(QPalette.ColorRole.ButtonText, QColor("#eff0f1"))
    p.setColor(QPalette.ColorRole.Highlight, QColor("#3daee9"))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor("#eff0f1"))
    p.setColor(QPalette.ColorRole.Mid, QColor("#3a3f44"))
    p.setColor(QPalette.ColorRole.PlaceholderText, QColor("#9da5ae"))
    p.setColor(QPalette.ColorRole.ToolTipBase, QColor("#2a2e32"))
    p.setColor(QPalette.ColorRole.ToolTipText, QColor("#eff0f1"))
    return p


def make_light_palette() -> QPalette:
    """Breeze-inspired light QPalette."""
    p = QPalette()
    p.setColor(QPalette.ColorRole.Window, QColor("#eff0f1"))
    p.setColor(QPalette.ColorRole.WindowText, QColor("#232629"))
    p.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    p.setColor(QPalette.ColorRole.AlternateBase, QColor("#f7f7f7"))
    p.setColor(QPalette.ColorRole.Text, QColor("#232629"))
    p.setColor(QPalette.ColorRole.Button, QColor("#fcfcfc"))
    p.setColor(QPalette.ColorRole.ButtonText, QColor("#232629"))
    p.setColor(QPalette.ColorRole.Highlight, QColor("#3daee9"))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    p.setColor(QPalette.ColorRole.Mid, QColor("#bdc3c7"))
    p.setColor(QPalette.ColorRole.PlaceholderText, QColor("#7f8c8d"))
    p.setColor(QPalette.ColorRole.ToolTipBase, QColor("#fcfcfc"))
    p.setColor(QPalette.ColorRole.ToolTipText, QColor("#232629"))
    return p


def apply_theme(app: QApplication, mode: str) -> None:
    """Apply System, Dark, or Light palette to QApplication."""
    if mode == "Dark":
        app.setStyle("Fusion")
        app.setPalette(make_dark_palette())
    elif mode == "Light":
        app.setStyle("Fusion")
        app.setPalette(make_light_palette())
    else:
        if _SYSTEM_STYLE:
            app.setStyle(_SYSTEM_STYLE)
        if _SYSTEM_PALETTE is not None:
            app.setPalette(QPalette(_SYSTEM_PALETTE))
