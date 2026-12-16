"""System maintenance helpers: orphans, package cache, search, and export."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__
from .models import ENV_C, SystemCapabilities, dir_size, format_bytes

_AUR_RPC_CACHE: dict[str, tuple[float, dict]] = {}
_PKGBUILD_CACHE: dict[str, tuple[float, str]] = {}
_AUR_CACHE_TTL_SECONDS = 300.0


@dataclass(slots=True)
class SearchResult:
    """Result from searching Official/AUR/Flatpak repositories."""

    repo: str
    name: str
    version: str
    description: str
    installed: bool = False
    compat: str = ""
    identifier: str = ""
    votes: int | None = None
    popularity: float | None = None
    pkgbase: str = ""


@dataclass(slots=True)
class PacmanHistoryEntry:
    """A parsed [ALPM] installed/upgraded/removed entry from pacman.log."""

    timestamp: str
    action: str  # "installed" | "upgraded" | "removed"
    package: str
    details: str


@dataclass(slots=True)
class MaintenanceStatus:
    """Current orphan packages and cache sizes."""

    orphans: list[str]
    pacman_cache_bytes: int
    aur_cache_bytes: int


def get_orphans() -> list[str]:
    """Return unused dependency packages (`pacman -Qdtq`)."""
    try:
        res = subprocess.run(
            ["pacman", "-Qdtq"],
            env=ENV_C,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0:
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def get_maintenance_status(caps: SystemCapabilities) -> MaintenanceStatus:
    """Collect orphan list and pacman/AUR cache disk usage."""
    orphans = get_orphans()
    pacman_cache = dir_size(Path("/var/cache/pacman/pkg"))
    aur_cache = 0
    for helper in caps.aur_helpers:
        aur_cache += dir_size(Path.home() / ".cache" / helper)
    return MaintenanceStatus(
        orphans=orphans,
        pacman_cache_bytes=pacman_cache,
        aur_cache_bytes=aur_cache,
    )


def parse_search_output(raw: str) -> list[SearchResult]:
    """Parse `pacman -Ss` / `paru -Ssa` style output."""
    results: list[SearchResult] = []
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        header = lines[i]
        if header and not header.startswith(" ") and "/" in header:
            parts = header.split()
            repo_name = parts[0]
            repo, _, name = repo_name.partition("/")
            version = parts[1] if len(parts) > 1 else ""
            installed = "[installed" in header.lower()
            desc = ""
            if i + 1 < len(lines) and lines[i + 1].startswith(" "):
                desc = lines[i + 1].strip()
                i += 1
            results.append(
                SearchResult(
                    repo=repo,
                    name=name,
                    version=version,
                    description=desc,
                    installed=installed,
                )
            )
        i += 1
    return results


def build_aur_cache_clean_cmd(caps: SystemCapabilities) -> list[str] | None:
    """Return an AUR-only cache clean command that never touches /var/cache/pacman/pkg."""
    helper = caps.active_aur_helper
    if not helper:
        return None
    if helper in ("paru", "yay"):
        return [helper, "-Sc", "--aur"]
    return None


def clean_aur_cache_dirs(caps: SystemCapabilities) -> int:
    """Safely remove ~/.cache/<helper> build/clone dirs for helpers without --aur."""
    removed_bytes = 0
    for helper in caps.aur_helpers:
        cache_dir = Path.home() / ".cache" / helper
        if cache_dir.is_dir():
            removed_bytes += dir_size(cache_dir)
            shutil.rmtree(cache_dir, ignore_errors=True)
    return removed_bytes


def _fetch_aur_metadata(names: list[str]) -> dict[str, dict]:
    """Batch-query AUR RPC v5 with session caching and User-Agent etiquette."""
    if not names:
        return {}
    now = time.monotonic()
    result: dict[str, dict] = {}
    missing: list[str] = []
    for n in names[:50]:
        cached = _AUR_RPC_CACHE.get(n)
        if cached and (now - cached[0]) < _AUR_CACHE_TTL_SECONDS:
            result[n] = cached[1]
        else:
            missing.append(n)

    if not missing:
        return result

    params = urllib.parse.urlencode([("arg[]", n) for n in missing])
    url = f"https://aur.archlinux.org/rpc/v5/info?{params}"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": f"arch-pkg-manager/{__version__}"}
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        for item in data.get("results", []):
            name = item.get("Name")
            if name:
                _AUR_RPC_CACHE[name] = (now, item)
                result[name] = item
    except Exception:
        pass
    return result


def _search_flatpak(query: str, limit: int = 15) -> list[SearchResult]:
    try:
        res = subprocess.run(
            [
                "flatpak",
                "search",
                "--columns=application,name,version,description",
                query,
            ],
            env=ENV_C,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            return []
        out: list[SearchResult] = []
        for line in res.stdout.splitlines()[:limit]:
            cols = line.split("\t")
            if len(cols) < 2:
                continue
            app_id = cols[0].strip()
            name = cols[1].strip() or app_id
            ver = cols[2].strip() if len(cols) > 2 else ""
            desc = cols[3].strip() if len(cols) > 3 else ""
            out.append(
                SearchResult(
                    repo="flatpak",
                    name=name,
                    version=ver or "latest",
                    description=desc,
                    installed=False,
                    compat="✓ Compatible (Flatpak Sandbox)",
                    identifier=app_id,
                )
            )
        return out
    except (OSError, subprocess.SubprocessError):
        return []


from typing import Callable


def stream_search_repositories(
    query: str,
    caps: SystemCapabilities,
    on_batch: Callable[[list[SearchResult], int], None],
    limit: int = 80,
) -> list[SearchResult]:
    """Stream Official/AUR results live via Popen, then append Flatpak & AUR votes."""
    q = query.strip()
    if not q:
        return []
    arch = platform.machine() or "x86_64"
    cmd = (
        [caps.active_aur_helper, "-Ss", q]
        if caps.active_aur_helper
        else ["pacman", "-Ss", q]
    )

    results: list[SearchResult] = []
    batch: list[SearchResult] = []
    pending_header: str | None = None

    def _flush_item(header: str, desc: str) -> None:
        parts = header.split()
        repo, _, name = parts[0].partition("/")
        version = parts[1] if len(parts) > 1 else ""
        installed = "[installed" in header.lower()
        compat = (
            f"✓ AUR ({arch} PKGBUILD)"
            if repo == "aur"
            else f"✓ Compatible (Native {arch})"
        )
        item = SearchResult(
            repo=repo,
            name=name,
            version=version,
            description=desc,
            installed=installed,
            compat=compat,
        )
        results.append(item)
        batch.append(item)

    with ThreadPoolExecutor(max_workers=1) as pool:
        f_fp = pool.submit(_search_flatpak, q, 15) if caps.flatpak else None

        try:
            proc = subprocess.Popen(
                cmd,
                env=ENV_C,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\n")
                if line and not line.startswith(" ") and "/" in line:
                    if pending_header is not None:
                        _flush_item(pending_header, "")
                        if len(results) >= limit:
                            break
                    pending_header = line
                elif pending_header is not None and line.startswith(" "):
                    _flush_item(pending_header, line.strip())
                    pending_header = None
                    if len(batch) >= 8:
                        on_batch(list(batch), len(results))
                        batch.clear()
                    if len(results) >= limit:
                        break
            if pending_header is not None and len(results) < limit:
                _flush_item(pending_header, "")
            if batch:
                on_batch(list(batch), len(results))
                batch.clear()
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass

        fp_results = f_fp.result() if f_fp else []

    if fp_results and len(results) < limit:
        room = limit - len(results)
        added = fp_results[:room]
        results.extend(added)
        if added:
            on_batch(added, len(results))

    # Enrich AUR items with votes/popularity/out-of-date status
    aur_names = [r.name for r in results if r.repo == "aur"]
    aur_meta = _fetch_aur_metadata(aur_names)
    for r in results:
        if r.repo == "aur":
            info = aur_meta.get(r.name)
            if info:
                r.votes = info.get("NumVotes")
                r.popularity = info.get("Popularity")
                r.pkgbase = info.get("PackageBase") or r.name
                if info.get("OutOfDate"):
                    r.compat = "⚠ AUR (Flagged Out-of-Date)"
                elif not info.get("Maintainer"):
                    r.compat = "⚠ AUR (Orphaned / No Maintainer)"

    return results


def search_repositories(
    query: str, caps: SystemCapabilities, limit: int = 80
) -> list[SearchResult]:
    """Search Official, AUR, and Flatpak repos with compatibility status."""
    q = query.strip()
    if not q:
        return []
    arch = platform.machine() or "x86_64"
    cmd = (
        [caps.active_aur_helper, "-Ss", q]
        if caps.active_aur_helper
        else ["pacman", "-Ss", q]
    )

    def _run_pac() -> list[SearchResult]:
        try:
            res = subprocess.run(
                cmd, env=ENV_C, capture_output=True, text=True, timeout=15, check=False
            )
            if res.returncode == 0:
                return parse_search_output(res.stdout)[:limit]
        except (OSError, subprocess.SubprocessError):
            pass
        return []

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_pac = pool.submit(_run_pac)
        f_fp = pool.submit(_search_flatpak, q, 15) if caps.flatpak else None
        results = f_pac.result()
        fp_results = f_fp.result() if f_fp else []

    aur_names = [r.name for r in results if r.repo == "aur"]
    aur_meta = _fetch_aur_metadata(aur_names)

    for r in results:
        if r.repo == "aur":
            info = aur_meta.get(r.name)
            if info:
                r.votes = info.get("NumVotes")
                r.popularity = info.get("Popularity")
                r.pkgbase = info.get("PackageBase") or r.name
                if info.get("OutOfDate"):
                    r.compat = "⚠ AUR (Flagged Out-of-Date)"
                elif not info.get("Maintainer"):
                    r.compat = "⚠ AUR (Orphaned / No Maintainer)"
                else:
                    r.compat = f"✓ AUR ({arch} PKGBUILD)"
            else:
                r.compat = f"✓ AUR ({arch} PKGBUILD)"
        else:
            r.compat = f"✓ Compatible (Native {arch})"

    return (results + fp_results)[:limit]


def get_package_name_suggestions() -> list[str]:
    """Return all official sync-repo package names for fast autocomplete."""
    try:
        res = subprocess.run(
            ["pacman", "-Ssq"],
            env=ENV_C,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0:
            return sorted(set(res.stdout.splitlines()))
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def fetch_package_details(
    result: SearchResult, caps: SystemCapabilities
) -> dict[str, str]:
    """Fetch full metadata (`pacman -Si` / `<helper> -Si` / `flatpak remote-info`)."""
    if result.repo == "flatpak" and result.identifier:
        try:
            res = subprocess.run(
                ["flatpak", "remote-info", "flathub", result.identifier],
                env=ENV_C,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0:
                fields: dict[str, str] = {}
                for line in res.stdout.splitlines():
                    if ":" in line:
                        k, _, v = line.partition(":")
                        fields[k.strip()] = v.strip()
                return fields
        except (OSError, subprocess.SubprocessError):
            pass
        return {}

    cmd = (
        [caps.active_aur_helper, "-Si", result.name]
        if result.repo == "aur" and caps.active_aur_helper
        else ["pacman", "-Si", result.name]
    )
    try:
        res = subprocess.run(
            cmd, env=ENV_C, capture_output=True, text=True, timeout=10, check=False
        )
        if res.returncode != 0:
            return {}
        fields = {}
        last_key = ""
        for line in res.stdout.splitlines():
            if len(line) > 16 and line[16:18] == ": ":
                key = line[:16].strip()
                fields[key] = line[18:].strip()
                last_key = key
            elif ":" in line and not line.startswith(" "):
                key, _, val = line.partition(":")
                key = key.strip()
                fields[key] = val.strip()
                last_key = key
            elif last_key and line.startswith(" "):
                fields[last_key] = f"{fields[last_key]} {line.strip()}".strip()
        return fields
    except (OSError, subprocess.SubprocessError):
        return {}


def fetch_aur_pkgbuild(pkgbase: str, timeout: int = 5) -> str:
    """Fetch raw PKGBUILD text from AUR cgit for a given PackageBase (cached 5m)."""
    base = pkgbase.strip()
    if not base:
        return "No PackageBase available."
    now = time.monotonic()
    cached = _PKGBUILD_CACHE.get(base)
    if cached and (now - cached[0]) < _AUR_CACHE_TTL_SECONDS:
        return cached[1]
    encoded = urllib.parse.quote(base, safe="")
    url = f"https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD?h={encoded}"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": f"arch-pkg-manager/{__version__}"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
        _PKGBUILD_CACHE[base] = (now, text)
        return text
    except Exception as exc:
        return f"Could not fetch PKGBUILD ({exc})"


def find_pacnew_pacsave() -> list[str]:
    """Detect pending .pacnew and .pacsave files under /etc."""
    if shutil.which("pacdiff"):
        try:
            res = subprocess.run(
                ["pacdiff", "-o"],
                env=ENV_C,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0:
                return [
                    line.strip()
                    for line in res.stdout.splitlines()
                    if line.strip()
                ]
        except (OSError, subprocess.SubprocessError):
            pass

    found: list[str] = []
    etc_dir = Path("/etc")
    if not etc_dir.is_dir():
        return found
    for root, _, files in os.walk(etc_dir, onerror=lambda _e: None):
        for fname in files:
            if fname.endswith((".pacnew", ".pacsave")):
                found.append(str(Path(root) / fname))
    found.sort()
    return found


_ALPM_LOG_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})[+-]\d{4}\]\s+\[ALPM\]\s+"
    r"(installed|upgraded|removed)\s+(\S+)\s+\((.+)\)$"
)


def parse_pacman_log(raw_log: str, limit: int = 300) -> list[PacmanHistoryEntry]:
    """Parse [ALPM] installed/upgraded/removed lines, newest first."""
    entries: list[PacmanHistoryEntry] = []
    for line in reversed(raw_log.splitlines()):
        m = _ALPM_LOG_RE.match(line.strip())
        if not m:
            continue
        ts, action, pkg, details = m.groups()
        entries.append(
            PacmanHistoryEntry(
                timestamp=ts.replace("T", " "),
                action=action,
                package=pkg,
                details=details,
            )
        )
        if len(entries) >= limit:
            break
    return entries


def read_pacman_history(
    log_path: Path = Path("/var/log/pacman.log"), limit: int = 300
) -> list[PacmanHistoryEntry]:
    """Read recent package transactions from /var/log/pacman.log."""
    try:
        if not log_path.is_file():
            return []
        return parse_pacman_log(
            log_path.read_text(encoding="utf-8", errors="ignore"), limit=limit
        )
    except OSError:
        return []


def export_package_lists(target_dir: Path) -> tuple[Path, Path]:
    """Export explicit official (`pkglist.txt`) and foreign/AUR (`aurlist.txt`) lists."""
    target_dir.mkdir(parents=True, exist_ok=True)
    off_file = target_dir / "pkglist.txt"
    aur_file = target_dir / "aurlist.txt"

    off_res = subprocess.run(
        ["pacman", "-Qqen"], env=ENV_C, capture_output=True, text=True, timeout=10, check=False
    )
    aur_res = subprocess.run(
        ["pacman", "-Qqem"], env=ENV_C, capture_output=True, text=True, timeout=10, check=False
    )
    off_file.write_text(off_res.stdout, encoding="utf-8")
    aur_file.write_text(aur_res.stdout, encoding="utf-8")
    return off_file, aur_file
