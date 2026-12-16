"""Check for available updates across official repos, AUR, and Flatpak."""

from __future__ import annotations

import email.utils
import re
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .models import ENV_C, PackageInfo, PackageSource, SystemCapabilities


@dataclass(slots=True)
class UpdateSummary:
    """Mapping of package identifier -> new version, grouped by source."""

    official: dict[str, str]
    aur: dict[str, str]
    flatpak: dict[str, str]
    errors: list[str]

    @property
    def total_count(self) -> int:
        return len(self.official) + len(self.aur) + len(self.flatpak)


@dataclass(slots=True)
class ArchNewsItem:
    """An Arch Linux news headline from the official RSS feed."""

    title: str
    link: str
    published: datetime


_PACMAN_UPGRADE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4})\]\s+\[PACMAN\]\s+starting full system upgrade"
)


def parse_last_full_upgrade_time(raw_log: str) -> datetime | None:
    """Return the timestamp of the most recent full system upgrade in pacman.log."""
    last_dt: datetime | None = None
    for line in raw_log.splitlines():
        m = _PACMAN_UPGRADE_RE.match(line)
        if m:
            try:
                last_dt = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S%z")
            except ValueError:
                continue
    return last_dt


def get_last_full_upgrade_time(
    log_path: Path = Path("/var/log/pacman.log"),
) -> datetime | None:
    """Read /var/log/pacman.log and return the latest full upgrade timestamp."""
    try:
        if not log_path.is_file():
            return None
        return parse_last_full_upgrade_time(
            log_path.read_text(encoding="utf-8", errors="ignore")
        )
    except OSError:
        return None


def parse_arch_news_rss(xml_bytes: bytes) -> list[ArchNewsItem]:
    """Parse Arch Linux RSS news XML into ArchNewsItem objects."""
    items: list[ArchNewsItem] = []
    root = ET.fromstring(xml_bytes)
    for item_el in root.findall("./channel/item"):
        title = (item_el.findtext("title") or "").strip()
        link = (item_el.findtext("link") or "").strip()
        pub_raw = (item_el.findtext("pubDate") or "").strip()
        if not title or not pub_raw:
            continue
        try:
            dt = email.utils.parsedate_to_datetime(pub_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            items.append(ArchNewsItem(title=title, link=link, published=dt))
        except (TypeError, ValueError):
            continue
    return items


def fetch_unread_arch_news(
    last_upgrade: datetime | None = None,
    timeout: int = 5,
) -> list[ArchNewsItem]:
    """Fetch Arch Linux news and return items published after last_upgrade."""
    if last_upgrade is None:
        last_upgrade = get_last_full_upgrade_time()
    try:
        req = urllib.request.Request(
            "https://archlinux.org/feeds/news/",
            headers={"User-Agent": f"arch-pkg-manager/{__version__}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()
        all_items = parse_arch_news_rss(xml_bytes)
    except Exception:
        return []

    if last_upgrade is None:
        return all_items[:5]
    return [it for it in all_items if it.published > last_upgrade]


def parse_pacman_updates(raw: str) -> dict[str, str]:
    """Parse lines like 'pkg 1.0-1 -> 1.1-1' from checkupdates or yay/paru -Qua."""
    updates: dict[str, str] = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "->":
            updates[parts[0]] = parts[3]
    return updates


def parse_flatpak_updates(raw: str) -> dict[str, str]:
    """Parse `flatpak remote-ls --updates --columns=application,version`."""
    updates: dict[str, str] = {}
    for line in raw.splitlines():
        cols = line.split("\t")
        if cols and cols[0].strip():
            app_id = cols[0].strip()
            ver = cols[1].strip() if len(cols) > 1 and cols[1].strip() else "update"
            updates[app_id] = ver
    return updates


def _check_official() -> tuple[dict[str, str], str | None]:
    try:
        res = subprocess.run(
            ["checkupdates"], env=ENV_C, capture_output=True, text=True, timeout=30, check=False
        )
        if res.returncode == 0:
            return parse_pacman_updates(res.stdout), None
        if res.returncode not in (0, 2) and res.stderr.strip():
            return {}, f"checkupdates: {res.stderr.strip()}"
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"checkupdates failed: {exc}"
    return {}, None


def _check_aur(helper: str) -> tuple[dict[str, str], str | None]:
    try:
        res = subprocess.run(
            [helper, "-Qua"], env=ENV_C, capture_output=True, text=True, timeout=30, check=False
        )
        if res.returncode == 0:
            return parse_pacman_updates(res.stdout), None
        if res.returncode not in (0, 1) and res.stderr.strip():
            return {}, f"{helper} -Qua: {res.stderr.strip()}"
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"AUR check failed: {exc}"
    return {}, None


def _check_flatpak() -> tuple[dict[str, str], str | None]:
    try:
        res = subprocess.run(
            ["flatpak", "remote-ls", "--updates", "--columns=application,version"],
            env=ENV_C,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode == 0:
            return parse_flatpak_updates(res.stdout), None
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"Flatpak check failed: {exc}"
    return {}, None


def check_all_updates(caps: SystemCapabilities) -> UpdateSummary:
    """Safely check Official, AUR, and Flatpak updates concurrently."""
    official: dict[str, str] = {}
    aur: dict[str, str] = {}
    flatpak: dict[str, str] = {}
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_off = pool.submit(_check_official) if caps.checkupdates else None
        f_aur = pool.submit(_check_aur, caps.active_aur_helper) if caps.active_aur_helper else None
        f_fp = pool.submit(_check_flatpak) if caps.flatpak else None

        if f_off:
            official, err = f_off.result()
            if err:
                errors.append(err)
        if f_aur:
            aur, err = f_aur.result()
            if err:
                errors.append(err)
        if f_fp:
            flatpak, err = f_fp.result()
            if err:
                errors.append(err)

    return UpdateSummary(
        official=official,
        aur=aur,
        flatpak=flatpak,
        errors=errors,
    )


def apply_updates_to_packages(
    packages: list[PackageInfo], summary: UpdateSummary
) -> None:
    """Attach available_version onto matching PackageInfo records."""
    for pkg in packages:
        if pkg.source == PackageSource.OFFICIAL:
            pkg.available_version = summary.official.get(pkg.name)
        elif pkg.source == PackageSource.AUR:
            pkg.available_version = summary.aur.get(pkg.name)
        elif pkg.source == PackageSource.FLATPAK:
            pkg.available_version = summary.flatpak.get(pkg.identifier)
        else:
            pkg.available_version = None
