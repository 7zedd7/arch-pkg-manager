"""Pre-flight conflict, dependency cascade, and safety analysis."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .models import (
    ENV_C,
    PackageInfo,
    PackageSource,
    SystemCapabilities,
    dir_size,
    is_valid_pkg_name,
)

PACMAN_DB_LOCK = Path("/var/lib/pacman/db.lck")

_GENERIC_NAMES = frozenset(
    {
        "app",
        "bin",
        "com",
        "dev",
        "doc",
        "etc",
        "font",
        "fonts",
        "gnome",
        "gtk",
        "icons",
        "java",
        "kde",
        "lib",
        "net",
        "node",
        "org",
        "perl",
        "python",
        "qt",
        "ruby",
        "rust",
        "sys",
        "themes",
        "tmp",
        "usr",
        "var",
        "xdg",
        "xfce",
    }
)


def is_pacman_db_locked() -> bool:
    """Return True if /var/lib/pacman/db.lck exists."""
    return PACMAN_DB_LOCK.exists()

CRITICAL_PACKAGES = frozenset(
    {
        "base",
        "glibc",
        "linux",
        "linux-lts",
        "linux-zen",
        "linux-cachyos",
        "linux-cachyos-eevdf",
        "pacman",
        "systemd",
        "systemd-libs",
        "bash",
        "coreutils",
        "filesystem",
        "plasma-desktop",
        "kwin",
    }
)


@dataclass(slots=True)
class PreflightReport:
    """Result of dry-run conflict & safety checks before an action."""

    action: str  # "install" | "update" | "update_all" | "uninstall"
    target: str
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    cascade_packages: list[str] = field(default_factory=list)
    user_data_paths: list[tuple[Path, int]] = field(default_factory=list)
    can_remove_only_pkg: bool = False
    has_dep_conflict: bool = False
    requires_confirmation: bool = False

    @property
    def has_issues(self) -> bool:
        return bool(self.warnings or self.errors or len(self.cascade_packages) > 1)


def find_user_data_paths(pkg: PackageInfo) -> list[tuple[Path, int]]:
    """Find existing user config/data/cache folders in ~ for a package."""
    home = Path.home()
    found: list[tuple[Path, int]] = []
    seen: set[Path] = set()

    if pkg.source == PackageSource.FLATPAK and pkg.identifier:
        fp_dir = home / ".var/app" / pkg.identifier
        if fp_dir.is_dir():
            found.append((fp_dir, dir_size(fp_dir)))
        return found

    def _is_safe_candidate(candidate: str) -> bool:
        low_c = candidate.lower()
        return len(low_c) >= 3 and low_c not in _GENERIC_NAMES

    candidates: list[str] = []
    if _is_safe_candidate(pkg.name):
        candidates.append(pkg.name)

    low = pkg.name.lower()
    for suffix in ("-bin", "-git", "-appimage", "-nightly", "-beta"):
        if low.endswith(suffix) and len(pkg.name) > len(suffix):
            stripped = pkg.name[: -len(suffix)]
            if len(stripped) >= 4 and _is_safe_candidate(stripped):
                candidates.append(stripped)

    if not candidates:
        return found

    base_dirs = (home / ".config", home / ".local/share", home / ".cache")
    for base in base_dirs:
        for candidate_name in candidates:
            for variant in (candidate_name, candidate_name.lower()):
                p = base / variant
                if p.is_dir() and p not in seen:
                    seen.add(p)
                    found.append((p, dir_size(p)))
    return found


def _run_dry(cmd: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=ENV_C,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def parse_pacman_errors(stderr: str) -> list[str]:
    """Extract conflict and dependency-break messages from pacman/helper stderr."""
    findings: list[str] = []
    for line in stderr.splitlines():
        clean = line.strip()
        if not clean:
            continue
        low = clean.lower()
        if any(
            kw in low
            for kw in (
                "conflict",
                "breaks dependency",
                "required by",
                "could not satisfy",
                "target not found",
                "unable to lock",
                "failed to prepare transaction",
            )
        ):
            findings.append(clean)
    return findings


def analyze_uninstall(pkg: PackageInfo) -> PreflightReport:
    """Dry-run uninstall to detect dependency cascades, conflicts, and user data."""
    report = PreflightReport(
        action="uninstall",
        target=pkg.name,
        user_data_paths=find_user_data_paths(pkg),
        requires_confirmation=True,
    )

    if pkg.name in CRITICAL_PACKAGES:
        report.warnings.append(
            f"CRITICAL SYSTEM PACKAGE: '{pkg.name}' is essential to your OS/desktop. "
            "Removing it may render your system unbootable or break your desktop."
        )

    if pkg.source in (PackageSource.OFFICIAL, PackageSource.AUR, PackageSource.LOCAL):
        res = _run_dry(["pacman", "-Rs", "--print-format", "%n %v", pkg.name])
        if res.returncode != 0:
            errs = parse_pacman_errors(f"{res.stderr}\n{res.stdout}")
            report.errors.extend(errs or [res.stderr.strip() or "Dry-run failed."])
            if any(
                kw in e.lower()
                for e in report.errors
                for kw in ("breaks dependency", "required by", "could not satisfy")
            ):
                report.has_dep_conflict = True
        else:
            cascade = [
                line.strip()
                for line in res.stdout.splitlines()
                if line.strip() and not line.startswith("::")
            ]
            report.cascade_packages = cascade
            if len(cascade) > 1:
                report.can_remove_only_pkg = True
                report.warnings.append(
                    f"Uninstalling '{pkg.name}' with -Rns will also remove {len(cascade) - 1} "
                    "other package(s) listed below."
                )
            for item in cascade:
                pkg_name = item.split()[0]
                if pkg_name in CRITICAL_PACKAGES and pkg_name != pkg.name:
                    report.warnings.append(
                        f"Cascade includes critical package '{pkg_name}'!"
                    )

    elif pkg.source == PackageSource.APPIMAGE:
        report.warnings.append(
            f"This will permanently delete the file: {pkg.identifier}"
        )

    return report


def analyze_update(
    pkg: PackageInfo,
    pending_official_count: int,
    caps: SystemCapabilities,
) -> PreflightReport:
    """Check partial-upgrade risks and conflicts before updating a single package."""
    report = PreflightReport(action="update", target=pkg.name)

    if pkg.source == PackageSource.OFFICIAL:
        if pending_official_count > 1:
            report.warnings.append(
                f"There are {pending_official_count} pending official updates. "
                "Arch Linux does NOT support partial upgrades—updating a single official "
                "package alone can break shared libraries. Proceeding will run a full "
                "system update (-Syu)."
            )
            report.requires_confirmation = True
    elif pkg.source == PackageSource.AUR:
        if pending_official_count > 0:
            report.warnings.append(
                f"You have {pending_official_count} pending official repo update(s). "
                "Building an AUR package before updating official libraries may fail or "
                "link against older libraries. Consider running 'Update All' first."
            )
            report.requires_confirmation = True
        if not caps.active_aur_helper:
            report.errors.append(
                "No AUR helper (paru/yay/pikaur) detected to build AUR updates."
            )
            report.requires_confirmation = True

    return report


def analyze_install(
    package_name: str,
    pending_official_count: int,
    caps: SystemCapabilities,
) -> PreflightReport:
    """Dry-run install check for conflicts and partial-upgrade hazards."""
    report = PreflightReport(action="install", target=package_name)
    name = package_name.strip()
    if not is_valid_pkg_name(name):
        report.errors.append(f"Invalid package name: '{name}'")
        report.requires_confirmation = True
        return report

    if pending_official_count > 0:
        report.warnings.append(
            f"{pending_official_count} official system update(s) are pending. "
            "Installing new packages without syncing (-Syu) can cause a partial upgrade."
        )
        report.requires_confirmation = True

    # Check official repo dry-run first
    res = _run_dry(["pacman", "-Sp", "--print-format", "%n %v", name])
    if res.returncode != 0:
        errs = parse_pacman_errors(res.stderr)
        # If not in official repos, check if AUR helper sees it
        if any("target not found" in e.lower() for e in errs) and caps.active_aur_helper:
            aur_info = _run_dry([caps.active_aur_helper, "-Si", name])
            if aur_info.returncode != 0:
                report.errors.append(
                    f"Package '{name}' was not found in official repos or AUR."
                )
            else:
                # Check if AUR package declares Conflicts With
                m = re.search(r"^Conflicts With\s*:\s*(.+)$", aur_info.stdout, re.M)
                if m and m.group(1).strip() != "None":
                    report.warnings.append(
                        f"AUR package '{name}' declares conflicts with: {m.group(1).strip()}"
                    )
                    report.requires_confirmation = True
        elif errs:
            report.errors.extend(errs)
            report.requires_confirmation = True

    return report
