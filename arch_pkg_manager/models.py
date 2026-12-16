"""Core data models for Arch Package Manager."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import os
from pathlib import Path
import re

ENV_C = {**os.environ, "LC_ALL": "C"}

_PKG_NAME_RE = re.compile(r"^[a-zA-Z0-9@._+][a-zA-Z0-9@._+-]*$")


def is_valid_pkg_name(name: str) -> bool:
    """Validate an Arch package name (rejects empty, whitespace, or leading '-')."""
    return bool(name and len(name) <= 128 and _PKG_NAME_RE.match(name))


def is_safe_http_url(url: str) -> bool:
    """Return True only for http:// or https:// URLs."""
    low = url.strip().lower()
    return low.startswith("https://") or low.startswith("http://")


def format_bytes(num: int) -> str:
    """Format a byte count into human-readable B/KiB/MiB/GiB."""
    if num <= 0:
        return "0 B"
    val = float(num)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if val < 1024.0 or unit == "GiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return "0 B"


def dir_size(path: Path) -> int:
    """Recursively compute size in bytes of a file or directory."""
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(path, onerror=lambda _e: None):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                pass
    return total


class PackageSource(str, Enum):
    """Where and how a package/software was installed."""

    OFFICIAL = "Official"
    AUR = "AUR"
    LOCAL = "Local"
    FLATPAK = "Flatpak"
    SNAP = "Snap"
    APPIMAGE = "AppImage"
    PIPX = "pipx"
    CARGO = "Cargo"


@dataclass(slots=True)
class SystemCapabilities:
    """Auto-detected package managers and AUR helpers on the system."""

    pacman: bool = True
    aur_helpers: list[str] = field(default_factory=list)
    active_aur_helper: str | None = None
    checkupdates: bool = False
    paccache: bool = False
    flatpak: bool = False
    snap: bool = False
    pipx: bool = False
    cargo: bool = False


@dataclass(slots=True)
class OptionalDep:
    """An optional dependency entry from `pacman -Qi`."""

    name: str
    description: str = ""
    installed: bool = False


@dataclass(slots=True)
class PackageInfo:
    """Unified representation of an installed software package."""

    name: str
    version: str
    source: PackageSource
    repo_or_origin: str = ""
    install_date: datetime | None = None
    install_reason: str = "Explicit"  # "Explicit" | "Dependency" | "App"
    size_bytes: int = 0
    description: str = ""
    url: str = ""
    depends_on: list[str] = field(default_factory=list)
    required_by: list[str] = field(default_factory=list)
    optional_deps: list[OptionalDep] = field(default_factory=list)
    available_version: str | None = None
    identifier: str = ""  # e.g. Flatpak app ID or AppImage file path

    @property
    def has_update(self) -> bool:
        return bool(self.available_version and self.available_version != self.version)

    @property
    def install_date_str(self) -> str:
        if self.install_date is None:
            return "Unknown"
        return self.install_date.strftime("%Y-%m-%d %H:%M")

    @property
    def size_str(self) -> str:
        return format_bytes(self.size_bytes) if self.size_bytes > 0 else "—"
