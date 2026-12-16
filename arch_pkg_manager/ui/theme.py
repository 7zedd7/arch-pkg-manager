"""In-app theme switcher (System / Dark / Light) with QSettings persistence."""

from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QHeaderView,
    QStyleFactory,
)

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


def _build_full_palette(
    *,
    window: str,
    window_text: str,
    base: str,
    alt_base: str,
    tooltip_base: str,
    tooltip_text: str,
    text: str,
    placeholder: str,
    button: str,
    button_text: str,
    bright_text: str,
    link: str,
    highlight: str,
    highlighted_text: str,
    mid: str,
    dark: str,
    light: str,
    disabled_text: str,
) -> QPalette:
    p = QPalette()
    roles = (
        (QPalette.ColorRole.Window, window),
        (QPalette.ColorRole.WindowText, window_text),
        (QPalette.ColorRole.Base, base),
        (QPalette.ColorRole.AlternateBase, alt_base),
        (QPalette.ColorRole.ToolTipBase, tooltip_base),
        (QPalette.ColorRole.ToolTipText, tooltip_text),
        (QPalette.ColorRole.Text, text),
        (QPalette.ColorRole.PlaceholderText, placeholder),
        (QPalette.ColorRole.Button, button),
        (QPalette.ColorRole.ButtonText, button_text),
        (QPalette.ColorRole.BrightText, bright_text),
        (QPalette.ColorRole.Link, link),
        (QPalette.ColorRole.Highlight, highlight),
        (QPalette.ColorRole.HighlightedText, highlighted_text),
        (QPalette.ColorRole.Mid, mid),
        (QPalette.ColorRole.Dark, dark),
        (QPalette.ColorRole.Light, light),
    )
    for role, hex_color in roles:
        c = QColor(hex_color)
        p.setColor(QPalette.ColorGroup.Active, role, c)
        p.setColor(QPalette.ColorGroup.Inactive, role, c)
        p.setColor(QPalette.ColorGroup.Disabled, role, c)

    dis = QColor(disabled_text)
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        p.setColor(QPalette.ColorGroup.Disabled, role, dis)
    return p


def make_dark_palette() -> QPalette:
    """Breeze-inspired dark QPalette with all roles populated."""
    return _build_full_palette(
        window="#1b1e20",
        window_text="#eff0f1",
        base="#141618",
        alt_base="#1e2226",
        tooltip_base="#2a2e32",
        tooltip_text="#eff0f1",
        text="#eff0f1",
        placeholder="#9da5ae",
        button="#2a2e32",
        button_text="#eff0f1",
        bright_text="#ffffff",
        link="#4dabf7",
        highlight="#3daee9",
        highlighted_text="#eff0f1",
        mid="#3a3f44",
        dark="#111315",
        light="#31363b",
        disabled_text="#6c757d",
    )


def make_light_palette() -> QPalette:
    """Breeze-inspired light QPalette with all roles populated."""
    return _build_full_palette(
        window="#eff0f1",
        window_text="#232629",
        base="#ffffff",
        alt_base="#f7f7f7",
        tooltip_base="#fcfcfc",
        tooltip_text="#232629",
        text="#232629",
        placeholder="#7f8c8d",
        button="#fcfcfc",
        button_text="#232629",
        bright_text="#ffffff",
        link="#1971c2",
        highlight="#3daee9",
        highlighted_text="#ffffff",
        mid="#bdc3c7",
        dark="#95a5a6",
        light="#ffffff",
        disabled_text="#95a5a6",
    )


def apply_theme(app: QApplication, mode: str) -> tuple[QPalette, bool]:
    """Clear stale stylesheets, switch style & palette, and re-polish all widgets."""
    app.setStyleSheet("")
    for top in app.topLevelWidgets():
        top.setStyleSheet("")

    if mode == "Dark":
        app.setStyle("Fusion")
        target_palette = make_dark_palette()
    elif mode == "Light":
        app.setStyle("Fusion")
        target_palette = make_light_palette()
    else:
        if _SYSTEM_STYLE:
            restored = QStyleFactory.create(_SYSTEM_STYLE)
            if restored is not None:
                app.setStyle(restored)
        target_palette = (
            QPalette(_SYSTEM_PALETTE)
            if _SYSTEM_PALETTE is not None
            else QPalette(app.palette())
        )

    app.setPalette(target_palette)
    style = app.style()
    for w in app.allWidgets():
        w.setPalette(target_palette)
        if style is not None:
            style.unpolish(w)
            style.polish(w)
        w.update()
        if isinstance(w, (QAbstractScrollArea, QHeaderView)):
            w.viewport().update()

    is_dark = target_palette.color(QPalette.ColorRole.Window).lightness() < 128
    return target_palette, is_dark
