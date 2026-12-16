"""Collect installed packages and software from all detected sources."""

from __future__ import annotations

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .models import ENV_C, OptionalDep, PackageInfo, PackageSource, SystemCapabilities

_SIZE_UNITS = {
    "B": 1,
    "kB": 1000,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
}


def _run(cmd: list[str], timeout: int = 15) -> str:
    try:
        res = subprocess.run(
            cmd,
            env=ENV_C,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.stdout if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_pacman_size(raw: str) -> int:
    """Convert pacman/flatpak size string like '10.15 MiB' or '537.4 MB' to bytes."""
    parts = raw.replace("\xa0", " ").strip().split()
    if len(parts) != 2:
        return 0
    try:
        val = float(parts[0])
    except ValueError:
        return 0
    return int(val * _SIZE_UNITS.get(parts[1], 1))


def parse_pacman_date(raw: str) -> datetime | None:
    """Parse pacman Install Date string in C or local format."""
    text = raw.strip()
    if not text or text == "None":
        return None
    # Try standard C-locale and localized formats (with or without trailing TZ)
    formats = (
        "%a %b %d %H:%M:%S %Y",
        "%a %d %b %Y %I:%M:%S %p %Z",
        "%a %d %b %Y %H:%M:%S %Z",
        "%a %d %b %Y %I:%M:%S %p",
        "%a %d %b %Y %H:%M:%S",
    )
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    # Fallback: strip trailing 3-5 char timezone abbreviation if present
    stripped = re.sub(r"\s+[A-Z]{2,5}$", "", text)
    if stripped != text:
        for fmt in formats:
            try:
                return datetime.strptime(stripped, fmt)
            except ValueError:
                continue
    return None


def parse_pacman_conf_repos(raw_conf: str) -> list[str]:
    """Extract configured repository names from /etc/pacman.conf text."""
    repos: list[str] = []
    for raw_line in raw_conf.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section and section.lower() != "options" and section not in repos:
                repos.append(section)
    return repos


def get_configured_repos() -> list[str]:
    """Read configured sync repos dynamically via pacman-conf or /etc/pacman.conf."""
    out = _run(["pacman-conf", "--repo-list"], timeout=5)
    if out.strip():
        return [line.strip() for line in out.splitlines() if line.strip()]
    conf_path = Path("/etc/pacman.conf")
    try:
        if conf_path.is_file():
            return parse_pacman_conf_repos(conf_path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        pass
    return []


def _get_repo_map() -> dict[str, str]:
    """Map package name -> configured sync repo dynamically."""
    configured = set(get_configured_repos())
    out = _run(["pacman", "-Sl"], timeout=10)
    repo_map: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            repo, pkg = parts[0], parts[1]
            if not configured or repo in configured:
                repo_map.setdefault(pkg, repo)
    return repo_map


def _get_foreign_set() -> set[str]:
    """Return package names not found in any sync repository (usually AUR)."""
    out = _run(["pacman", "-Qm"], timeout=10)
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def parse_optional_deps(lines: list[str]) -> list[OptionalDep]:
    """Parse multi-line `Optional Deps` entries from `pacman -Qi`."""
    deps: list[OptionalDep] = []
    for raw in lines:
        text = raw.strip()
        if not text or text == "None":
            continue
        installed = text.endswith("[installed]")
        if installed:
            text = text[: -len("[installed]")].strip()
        if ":" in text:
            pkg_name, _, desc = text.partition(":")
            deps.append(
                OptionalDep(
                    name=pkg_name.strip().split()[0],
                    description=desc.strip(),
                    installed=installed,
                )
            )
        else:
            deps.append(
                OptionalDep(
                    name=text.split()[0],
                    description="",
                    installed=installed,
                )
            )
    return deps


def parse_pacman_qi(
    raw_output: str,
    repo_map: dict[str, str],
    foreign_set: set[str],
) -> list[PackageInfo]:
    """Parse `LC_ALL=C pacman -Qi` output into PackageInfo objects."""
    packages: list[PackageInfo] = []
    blocks = raw_output.strip().split("\n\n")
    for block in blocks:
        if not block.strip():
            continue
        fields: dict[str, str] = {}
        opt_lines: list[str] = []
        last_key = ""
        for line in block.splitlines():
            if len(line) > 16 and line[16:18] == ": ":
                key = line[:16].strip()
                val = line[18:].strip()
                fields[key] = val
                last_key = key
                if key == "Optional Deps":
                    opt_lines.append(val)
            elif ":" in line and not line.startswith(" "):
                key, _, val = line.partition(":")
                key = key.strip()
                fields[key] = val.strip()
                last_key = key
                if key == "Optional Deps":
                    opt_lines.append(val.strip())
            elif last_key and line.startswith(" "):
                if last_key == "Optional Deps":
                    opt_lines.append(line.strip())
                else:
                    fields[last_key] = f"{fields[last_key]} {line.strip()}".strip()

        name = fields.get("Name", "")
        if not name:
            continue

        is_foreign = name in foreign_set
        if is_foreign:
            source = PackageSource.AUR
            origin = "AUR"
        else:
            source = PackageSource.OFFICIAL
            origin = repo_map.get(name) or fields.get("Installed From", "")
            if not origin or origin == "None":
                origin = "official"

        reason_raw = fields.get("Install Reason", "")
        reason = "Dependency" if "dependency" in reason_raw.lower() else "Explicit"

        deps_raw = fields.get("Depends On", "")
        depends_on = [] if deps_raw in ("", "None") else deps_raw.split()

        req_raw = fields.get("Required By", "")
        required_by = [] if req_raw in ("", "None") else req_raw.split()

        url = fields.get("URL", "")
        if url == "None":
            url = ""

        packages.append(
            PackageInfo(
                name=name,
                version=fields.get("Version", ""),
                source=source,
                repo_or_origin=origin,
                install_date=parse_pacman_date(fields.get("Install Date", "")),
                install_reason=reason,
                size_bytes=parse_pacman_size(fields.get("Installed Size", "")),
                description=fields.get("Description", ""),
                url=url,
                depends_on=depends_on,
                required_by=required_by,
                optional_deps=parse_optional_deps(opt_lines),
                identifier=name,
            )
        )
    return packages


def collect_pacman_packages() -> list[PackageInfo]:
    """Collect all official and AUR/foreign packages from pacman in parallel."""
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_qi = pool.submit(_run, ["pacman", "-Qi"], 20)
        f_repo = pool.submit(_get_repo_map)
        f_foreign = pool.submit(_get_foreign_set)
        raw = f_qi.result()
        if not raw:
            return []
        repo_map = f_repo.result()
        foreign_set = f_foreign.result()
    return parse_pacman_qi(raw, repo_map, foreign_set)


def _flatpak_install_date(app_id: str, installation: str) -> datetime | None:
    base = (
        Path.home() / ".local/share/flatpak/app"
        if installation == "user"
        else Path("/var/lib/flatpak/app")
    )
    deploy = base / app_id / "current/active"
    try:
        if deploy.exists():
            return datetime.fromtimestamp(deploy.stat().st_mtime)
    except OSError:
        pass
    return None


def collect_flatpak_packages() -> list[PackageInfo]:
    """Collect installed Flatpak applications."""
    out = _run(
        [
            "flatpak",
            "list",
            "--app",
            "--columns=application,name,version,branch,origin,installation,size",
        ],
        timeout=15,
    )
    packages: list[PackageInfo] = []
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        app_id = cols[0].strip()
        name = cols[1].strip() or app_id
        version = cols[2].strip() if len(cols) > 2 and cols[2].strip() else (
            cols[3].strip() if len(cols) > 3 else ""
        )
        origin = cols[4].strip() if len(cols) > 4 else "flathub"
        installation = cols[5].strip() if len(cols) > 5 else "system"
        size_bytes = parse_pacman_size(cols[6]) if len(cols) > 6 else 0
        packages.append(
            PackageInfo(
                name=name,
                version=version or "latest",
                source=PackageSource.FLATPAK,
                repo_or_origin=f"{origin} ({installation})",
                install_date=_flatpak_install_date(app_id, installation),
                install_reason="Explicit",
                size_bytes=size_bytes,
                description=f"Flatpak App ID: {app_id}",
                identifier=app_id,
            )
        )
    return packages


def collect_snap_packages() -> list[PackageInfo]:
    """Collect installed Snap packages if snap is available."""
    out = _run(["snap", "list"], timeout=10)
    packages: list[PackageInfo] = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        packages.append(
            PackageInfo(
                name=parts[0],
                version=parts[1],
                source=PackageSource.SNAP,
                repo_or_origin="snapcraft",
                install_reason="Explicit",
                identifier=parts[0],
            )
        )
    return packages


def collect_appimages() -> list[PackageInfo]:
    """Scan common directories for AppImage executables."""
    search_dirs = [
        Path.home() / "Applications",
        Path.home() / ".local/bin",
    ]
    packages: list[PackageInfo] = []
    seen: set[Path] = set()
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for item in directory.iterdir():
            if not item.is_file():
                continue
            if item.name.lower().endswith(".appimage") and item not in seen:
                seen.add(item)
                try:
                    st = item.stat()
                    mtime = datetime.fromtimestamp(st.st_mtime)
                    size = st.st_size
                except OSError:
                    mtime = None
                    size = 0
                packages.append(
                    PackageInfo(
                        name=item.stem,
                        version="AppImage",
                        source=PackageSource.APPIMAGE,
                        repo_or_origin=str(directory),
                        install_date=mtime,
                        install_reason="Explicit",
                        size_bytes=size,
                        description=f"Executable: {item}",
                        identifier=str(item),
                    )
                )
    return packages


def collect_pipx_packages() -> list[PackageInfo]:
    """Collect CLI tools installed via pipx."""
    out = _run(["pipx", "list", "--json"], timeout=10)
    if not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    packages: list[PackageInfo] = []
    for name, info in data.get("venvs", {}).items():
        meta = info.get("metadata", {}).get("main_package", {})
        packages.append(
            PackageInfo(
                name=name,
                version=meta.get("package_version", ""),
                source=PackageSource.PIPX,
                repo_or_origin="PyPI (pipx)",
                install_reason="Explicit",
                identifier=name,
            )
        )
    return packages


def collect_all_packages(caps: SystemCapabilities) -> list[PackageInfo]:
    """Collect packages from all detected sources."""
    items: list[PackageInfo] = []
    if caps.pacman:
        items.extend(collect_pacman_packages())
    if caps.flatpak:
        items.extend(collect_flatpak_packages())
    if caps.snap:
        items.extend(collect_snap_packages())
    items.extend(collect_appimages())
    if caps.pipx:
        items.extend(collect_pipx_packages())
    items.sort(key=lambda p: p.name.lower())
    return items
