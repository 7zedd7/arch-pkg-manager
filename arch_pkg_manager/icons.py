"""Resolve application icons from .desktop entries and the system icon theme."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from PySide6.QtGui import QIcon

from .models import PackageInfo, PackageSource

_DESKTOP_DIRS = (
    Path("/usr/share/applications"),
    Path("/usr/local/share/applications"),
    Path.home() / ".local/share/applications",
    Path("/var/lib/flatpak/exports/share/applications"),
    Path.home() / ".local/share/flatpak/exports/share/applications",
)


def _strip_pkg_suffix(name: str) -> str:
    for suffix in ("-bin", "-git", "-appimage", "-nightly", "-beta"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def build_desktop_icon_map() -> dict[str, str]:
    """Scan .desktop files and map app/exec/desktop-id keys -> Icon name or path."""
    mapping: dict[str, str] = {}
    for folder in _DESKTOP_DIRS:
        if not folder.is_dir():
            continue
        try:
            entries = list(folder.glob("*.desktop"))
        except OSError:
            continue
        for desktop_file in entries:
            icon_val = ""
            exec_bin = ""
            app_name = ""
            wm_class = ""
            in_main = False
            try:
                for raw_line in desktop_file.read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("["):
                        in_main = line == "[Desktop Entry]"
                        continue
                    if not in_main or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    key = key.strip()
                    val = val.strip()
                    if key == "Icon" and not icon_val:
                        icon_val = val
                    elif key == "Exec" and not exec_bin:
                        first = val.split()[0] if val.split() else ""
                        exec_bin = os.path.basename(first).strip('"').strip("'")
                    elif key == "Name" and not app_name:
                        app_name = val.lower()
                    elif key == "StartupWMClass" and not wm_class:
                        wm_class = val.lower()
            except OSError:
                continue

            if not icon_val:
                continue
            stem = desktop_file.stem.lower()
            mapping.setdefault(stem, icon_val)
            if exec_bin:
                mapping.setdefault(exec_bin.lower(), icon_val)
            if app_name:
                mapping.setdefault(app_name, icon_val)
            if wm_class:
                mapping.setdefault(wm_class, icon_val)
    return mapping


_SWCATALOG_ICONS = Path("/usr/share/swcatalog/icons")


def build_swcatalog_icon_map() -> dict[str, str]:
    """Index Arch AppStream icons (/usr/share/swcatalog/icons/*/64x64/<pkg>_*)."""
    mapping: dict[str, str] = {}
    if not _SWCATALOG_ICONS.is_dir():
        return mapping
    for repo_dir in _SWCATALOG_ICONS.iterdir():
        size_dir = repo_dir / "64x64"
        if not size_dir.is_dir():
            continue
        try:
            for icon_file in size_dir.iterdir():
                if not icon_file.is_file():
                    continue
                pkg_key = icon_file.name.split("_", 1)[0].lower()
                if pkg_key:
                    mapping.setdefault(pkg_key, str(icon_file))
        except OSError:
            continue
    return mapping


class PackageIconResolver:
    """Cached QIcon lookup for installed and searchable packages."""

    def __init__(self) -> None:
        self._desktop_map = build_desktop_icon_map()
        self._swcatalog_map = build_swcatalog_icon_map()
        self._fallback_pkg: QIcon | None = None
        self._fallback_app: QIcon | None = None

    def _ensure_fallbacks(self) -> None:
        if self._fallback_pkg is None:
            self._fallback_pkg = QIcon.fromTheme(
                "package-x-generic", QIcon.fromTheme("application-x-executable")
            )
            self._fallback_app = QIcon.fromTheme(
                "application-x-executable", self._fallback_pkg
            )

    @lru_cache(maxsize=2048)
    def _resolve_by_key(
        self, name: str, identifier: str, source_val: str, is_dep: bool
    ) -> QIcon:
        self._ensure_fallbacks()
        candidates: list[str] = []
        low_name = name.lower()
        stripped = _strip_pkg_suffix(low_name)

        if identifier:
            candidates.append(identifier.lower())
        candidates.append(low_name)
        if stripped != low_name:
            candidates.append(stripped)

        # 1. Check .desktop icon map
        for key in candidates:
            icon_ref = self._desktop_map.get(key)
            if icon_ref:
                if os.path.isabs(icon_ref) and os.path.isfile(icon_ref):
                    ic = QIcon(icon_ref)
                    if not ic.isNull():
                        return ic
                ic = QIcon.fromTheme(icon_ref)
                if not ic.isNull():
                    return ic

        # 2. Direct theme lookup by package name
        for key in candidates:
            ic = QIcon.fromTheme(key)
            if not ic.isNull():
                return ic

        # 3. Arch AppStream swcatalog cache (great for uninstalled packages)
        for key in candidates:
            sw_path = self._swcatalog_map.get(key)
            if sw_path:
                ic = QIcon(sw_path)
                if not ic.isNull():
                    return ic

        # 4. Fallback icon
        if source_val in (PackageSource.FLATPAK.value, PackageSource.APPIMAGE.value):
            return self._fallback_app or QIcon()
        return (self._fallback_pkg if is_dep else self._fallback_app) or QIcon()

    def icon_for(self, pkg: PackageInfo) -> QIcon:
        return self._resolve_by_key(
            pkg.name,
            pkg.identifier,
            pkg.source.value,
            pkg.install_reason == "Dependency",
        )

    def icon_for_search(self, name: str, identifier: str = "", repo: str = "") -> QIcon:
        return self._resolve_by_key(
            name,
            identifier,
            PackageSource.FLATPAK.value if repo == "flatpak" else PackageSource.OFFICIAL.value,
            False,
        )
