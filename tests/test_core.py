"""Unit tests for inventory parsing, update parsing, and conflict analysis."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from arch_pkg_manager.conflicts import (
    CRITICAL_PACKAGES,
    analyze_install,
    find_user_data_paths,
    parse_pacman_errors,
)
from arch_pkg_manager.detector import SystemProfile
from arch_pkg_manager.inventory import (
    parse_pacman_conf_repos,
    parse_pacman_date,
    parse_pacman_qi,
    parse_pacman_size,
)
from arch_pkg_manager.maintenance import (
    build_aur_cache_clean_cmd,
    parse_pacman_log,
    parse_search_output,
)
from arch_pkg_manager.models import (
    PackageInfo,
    PackageSource,
    SystemCapabilities,
    format_bytes,
    is_safe_http_url,
    is_valid_pkg_name,
)
from arch_pkg_manager.runner import is_pacman_transaction_cmd
from arch_pkg_manager.updates import (
    parse_arch_news_rss,
    parse_flatpak_updates,
    parse_last_full_upgrade_time,
    parse_pacman_updates,
)


SAMPLE_QI = """\
Name            : ripgrep
Version         : 14.1.1-1
Description     : A search tool that combines the usability of ag with the raw speed of grep
URL             : https://github.com/BurntSushi/ripgrep
Depends On      : gcc-libs  pcre2
Required By     : None
Installed Size  : 4.50 MiB
Install Date    : Thu 03 Dec 2026 11:45:07 AM IST
Install Reason  : Explicitly installed

Name            : yay-bin
Version         : 12.4.2-1
Description     : Yet another yogurt. Pacman wrapper and AUR helper
URL             : https://github.com/Jguer/yay
Depends On      : pacman  git
Required By     : None
Installed Size  : 10.00 MiB
Install Date    : Fri 04 Dec 2026 09:10:00 AM IST
Install Reason  : Explicitly installed
"""


class CoreTests(unittest.TestCase):
    def test_parse_pacman_size(self) -> None:
        self.assertEqual(parse_pacman_size("10.00 MiB"), 10 * 1024 * 1024)
        self.assertEqual(parse_pacman_size("512 KiB"), 512 * 1024)
        self.assertEqual(parse_pacman_size("bad"), 0)

    def test_parse_pacman_date(self) -> None:
        dt = parse_pacman_date("Thu 03 Dec 2026 11:45:07 AM IST")
        self.assertIsNotNone(dt)
        assert dt is not None
        self.assertEqual((dt.year, dt.month, dt.day), (2026, 12, 3))

    def test_parse_pacman_qi_sources(self) -> None:
        pkgs = parse_pacman_qi(
            SAMPLE_QI,
            repo_map={"ripgrep": "extra"},
            foreign_set={"yay-bin"},
        )
        self.assertEqual(len(pkgs), 2)
        self.assertEqual(pkgs[0].source, PackageSource.OFFICIAL)
        self.assertEqual(pkgs[0].repo_or_origin, "extra")
        self.assertEqual(pkgs[1].source, PackageSource.AUR)
        self.assertEqual(pkgs[1].repo_or_origin, "AUR")

    def test_parse_updates(self) -> None:
        upd = parse_pacman_updates("linux 7.3.7-1 -> 7.3.8-1\nparu 2.0-1 -> 2.1-1\n")
        self.assertEqual(upd, {"linux": "7.3.8-1", "paru": "2.1-1"})
        fp = parse_flatpak_updates("com.spotify.Client\t1.2.3\n")
        self.assertEqual(fp, {"com.spotify.Client": "1.2.3"})

    def test_parse_pacman_errors(self) -> None:
        stderr = (
            "error: unresolvable package conflicts detected\n"
            ":: foo and bar are in conflict\n"
            "unrelated info line\n"
        )
        errs = parse_pacman_errors(stderr)
        self.assertEqual(len(errs), 2)
        self.assertIn("pacman", CRITICAL_PACKAGES)

    def test_parse_search_and_format_bytes(self) -> None:
        raw = (
            "extra/btop 1.4.0-1 [installed]\n"
            "    A monitor of system resources\n"
            "aur/yay-bin 12.4.2-1 (+120 5.0)\n"
            "    Yet another yogurt\n"
        )
        res = parse_search_output(raw)
        self.assertEqual(len(res), 2)
        self.assertEqual((res[0].repo, res[0].name, res[0].installed), ("extra", "btop", True))
        self.assertEqual((res[1].repo, res[1].name, res[1].installed), ("aur", "yay-bin", False))
        self.assertEqual(format_bytes(2048), "2.0 KiB")

    def test_system_profile_suggestions(self) -> None:
        kde = SystemProfile("x86_64", "KDE", "Wayland", ["AMD"])
        self.assertIn("plasma", kde.suggested_keywords())
        self.assertIn("radeon", kde.suggested_keywords())

        gnome = SystemProfile("x86_64", "GNOME", "X11", ["NVIDIA"])
        self.assertIn("gnome", gnome.suggested_keywords())
        self.assertIn("nvidia", gnome.suggested_keywords())

        hypr = SystemProfile("aarch64", "Hyprland", "Wayland", ["Intel"])
        self.assertIn("hyprland", hypr.suggested_keywords())
        self.assertIn("intel", hypr.suggested_keywords())

    def test_parse_pacman_conf_repos(self) -> None:
        conf = """
        [options]
        HoldPkg = pacman glibc
        [core]
        Include = /etc/pacman.d/mirrorlist
        [extra]
        [custom-repo]
        """
        self.assertEqual(parse_pacman_conf_repos(conf), ["core", "extra", "custom-repo"])

    def test_aur_cache_clean_cmd_isolated(self) -> None:
        caps_paru = SystemCapabilities(aur_helpers=["paru"], active_aur_helper="paru")
        self.assertEqual(build_aur_cache_clean_cmd(caps_paru), ["paru", "-Sc", "--aur"])
        caps_pikaur = SystemCapabilities(aur_helpers=["pikaur"], active_aur_helper="pikaur")
        self.assertIsNone(build_aur_cache_clean_cmd(caps_pikaur))

    def test_is_pacman_transaction_cmd(self) -> None:
        self.assertTrue(is_pacman_transaction_cmd(["pkexec", "pacman", "-Rns", "vlc"]))
        self.assertTrue(is_pacman_transaction_cmd(["bash", "-lc", "paru -Syu && flatpak update -y"]))
        self.assertFalse(is_pacman_transaction_cmd(["flatpak", "update", "-y"]))

    def test_find_user_data_paths_safe_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".config/go").mkdir(parents=True)
            (home / ".config/gtk").mkdir(parents=True)
            (home / ".config/vlc").mkdir(parents=True)
            (home / ".var/app/org.videolan.VLC").mkdir(parents=True)

            with patch("pathlib.Path.home", return_value=home):
                self.assertEqual(
                    find_user_data_paths(PackageInfo("go", "1.2", PackageSource.OFFICIAL)),
                    [],
                )
                self.assertEqual(
                    find_user_data_paths(PackageInfo("gtk", "4.0", PackageSource.OFFICIAL)),
                    [],
                )
                vlc_paths = find_user_data_paths(
                    PackageInfo("vlc", "3.0", PackageSource.OFFICIAL)
                )
                self.assertEqual([p for p, _ in vlc_paths], [home / ".config/vlc"])
                fp_paths = find_user_data_paths(
                    PackageInfo(
                        "VLC",
                        "3.0",
                        PackageSource.FLATPAK,
                        identifier="org.videolan.VLC",
                    )
                )
                self.assertEqual(
                    [p for p, _ in fp_paths], [home / ".var/app/org.videolan.VLC"]
                )

    def test_parse_optdepends_in_qi(self) -> None:
        qi_with_opt = """\
Name            : pacman
Version         : 7.1.0-1
Description     : Package manager
Depends On      : bash
Optional Deps   : perl-locale-gettext: translation support
                  ttf-firacode-nerd: pretty progress bar [installed]
Required By     : base
Installed Size  : 10.00 MiB
Install Date    : Thu 03 Dec 2026 11:45:07 AM IST
Install Reason  : Explicitly installed
"""
        pkgs = parse_pacman_qi(qi_with_opt, {"pacman": "core"}, set())
        self.assertEqual(len(pkgs), 1)
        opts = pkgs[0].optional_deps
        self.assertEqual(len(opts), 2)
        self.assertEqual((opts[0].name, opts[0].installed), ("perl-locale-gettext", False))
        self.assertEqual((opts[1].name, opts[1].installed), ("ttf-firacode-nerd", True))

    def test_arch_news_xml_and_upgrade_comparison(self) -> None:
        rss = b"""<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Manual intervention required for foo</title>
            <link>https://archlinux.org/news/foo/</link>
            <pubDate>Tue, 15 Dec 2026 12:00:00 +0000</pubDate>
          </item>
          <item>
            <title>Old news item</title>
            <link>https://archlinux.org/news/old/</link>
            <pubDate>Mon, 01 Dec 2026 12:00:00 +0000</pubDate>
          </item>
        </channel></rss>"""
        log = (
            "[2026-12-10T10:00:00+0000] [PACMAN] starting full system upgrade\n"
            "[2026-12-12T10:00:00+0000] [PACMAN] starting full system upgrade\n"
        )
        last_upd = parse_last_full_upgrade_time(log)
        self.assertIsNotNone(last_upd)
        assert last_upd is not None
        items = parse_arch_news_rss(rss)
        self.assertEqual(len(items), 2)
        unread = [it for it in items if it.published > last_upd]
        self.assertEqual(len(unread), 1)
        self.assertEqual(unread[0].title, "Manual intervention required for foo")

    def test_parse_pacman_log_history(self) -> None:
        raw = (
            "[2026-12-10T09:00:00+0530] [ALPM] installed btop (1.4.0-1)\n"
            "[2026-12-11T10:15:00+0530] [PACMAN] starting full system upgrade\n"
            "[2026-12-11T10:16:00+0530] [ALPM] upgraded linux (7.3.7-1 -> 7.3.8-1)\n"
            "[2026-12-12T11:00:00+0530] [ALPM] removed oldpkg (1.0-1)\n"
        )
        entries = parse_pacman_log(raw)
        self.assertEqual(len(entries), 3)
        self.assertEqual((entries[0].action, entries[0].package), ("removed", "oldpkg"))
        self.assertEqual((entries[1].action, entries[1].package), ("upgraded", "linux"))
        self.assertEqual((entries[2].action, entries[2].package), ("installed", "btop"))

    def test_pkg_name_and_url_hygiene(self) -> None:
        self.assertTrue(is_valid_pkg_name("btop"))
        self.assertTrue(is_valid_pkg_name("visual-studio-code-bin"))
        self.assertTrue(is_valid_pkg_name("lib32-mesa+git"))
        self.assertFalse(is_valid_pkg_name(""))
        self.assertFalse(is_valid_pkg_name("-Syu"))
        self.assertFalse(is_valid_pkg_name("foo; rm -rf /"))

        self.assertTrue(is_safe_http_url("https://archlinux.org/news/"))
        self.assertTrue(is_safe_http_url("http://example.com"))
        self.assertFalse(is_safe_http_url("javascript:alert(1)"))
        self.assertFalse(is_safe_http_url("file:///etc/passwd"))

        rep = analyze_install("--noconfirm", 0, SystemCapabilities())
        self.assertTrue(rep.errors)


if __name__ == "__main__":
    unittest.main()
