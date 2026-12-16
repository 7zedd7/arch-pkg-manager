"""Auto-detect installed AUR helpers, package managers, and system profile."""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass
from pathlib import Path
from .models import SystemCapabilities

AUR_HELPER_PRIORITY = ("paru", "yay", "pikaur", "trizen", "aurman")

_GPU_VENDORS = {
    "0x1002": "AMD",
    "0x10de": "NVIDIA",
    "0x8086": "Intel",
}


@dataclass(slots=True)
class SystemProfile:
    """Runtime hardware and desktop environment profile for tailored suggestions."""

    arch: str
    desktop: str
    session: str
    gpus: list[str]

    @property
    def summary(self) -> str:
        gpu_str = ", ".join(self.gpus) if self.gpus else "Unknown GPU"
        return f"{self.arch} · {self.desktop} · {self.session} · {gpu_str}"

    def suggested_keywords(self) -> list[str]:
        """Return search keywords tailored to this user's DE, session, and GPU."""
        kws: list[str] = []
        de = self.desktop.lower()
        if "kde" in de or "plasma" in de:
            kws.extend(["kde", "plasma"])
        elif "gnome" in de:
            kws.extend(["gnome", "gtk"])
        elif "hyprland" in de:
            kws.extend(["hyprland", "waybar"])
        elif "sway" in de:
            kws.extend(["sway", "waybar"])
        elif "xfce" in de:
            kws.append("xfce")

        if self.session.lower() == "wayland":
            kws.append("wayland")

        for gpu in self.gpus:
            if gpu == "AMD":
                kws.append("radeon")
            elif gpu == "NVIDIA":
                kws.append("nvidia")
            elif gpu == "Intel":
                kws.append("intel")

        for base in ("browser", "video", "editor", "monitor"):
            if base not in kws:
                kws.append(base)
        return kws[:8]


def detect_system_profile() -> SystemProfile:
    """Detect architecture, desktop environment, Wayland/X11, and GPU vendors."""
    arch = platform.machine() or "x86_64"
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "Linux").split(":")[0] or "Linux"
    session = os.environ.get("XDG_SESSION_TYPE", "tty").capitalize()

    gpus: list[str] = []
    drm_dir = Path("/sys/class/drm")
    if drm_dir.is_dir():
        for card in sorted(drm_dir.glob("card[0-9]*/device/vendor")):
            try:
                vid = card.read_text(encoding="utf-8").strip().lower()
                name = _GPU_VENDORS.get(vid)
                if name and name not in gpus:
                    gpus.append(name)
            except OSError:
                pass

    return SystemProfile(arch=arch, desktop=desktop, session=session, gpus=gpus)


def detect_capabilities() -> SystemCapabilities:
    """Probe PATH for pacman, AUR helpers, and secondary package managers."""
    aur_helpers = [h for h in AUR_HELPER_PRIORITY if shutil.which(h) is not None]
    return SystemCapabilities(
        pacman=shutil.which("pacman") is not None,
        aur_helpers=aur_helpers,
        active_aur_helper=aur_helpers[0] if aur_helpers else None,
        checkupdates=shutil.which("checkupdates") is not None,
        paccache=shutil.which("paccache") is not None,
        flatpak=shutil.which("flatpak") is not None,
        snap=shutil.which("snap") is not None,
        pipx=shutil.which("pipx") is not None,
        cargo=shutil.which("cargo") is not None,
    )
