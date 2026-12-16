"""Safety, sanitization, and input-hygiene tests."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from arch_pkg_manager.conflicts import (
    CRITICAL_PACKAGES,
    PreflightReport,
    analyze_install,
    analyze_uninstall,
    find_user_data_paths,
)
from arch_pkg_manager.maintenance import SearchResult
from arch_pkg_manager.models import (
    PackageInfo,
    PackageSource,
    SystemCapabilities,
    is_safe_http_url,
    is_valid_pkg_name,
)
from arch_pkg_manager.runner import _DETACHED_THREADS
from arch_pkg_manager.ui.dialogs import (
    ConflictWarningDialog,
    InstallPackageDialog,
    UpdateAllDialog,
)
from arch_pkg_manager.ui.main_window import MainWindow
from arch_pkg_manager.ui.theme import snapshot_system_theme
from arch_pkg_manager.updates import ArchNewsItem

_APP = QApplication.instance() or QApplication(sys.argv)


class SafetyTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        for t in list(_DETACHED_THREADS):
            t.wait(5000)
        _DETACHED_THREADS.clear()
    def test_critical_package_warning_and_no_rdd(self) -> None:
        self.assertIn("glibc", CRITICAL_PACKAGES)
        self.assertIn("systemd", CRITICAL_PACKAGES)
        with patch("arch_pkg_manager.conflicts._run_dry") as mock_dry:
            mock_dry.return_value.returncode = 1
            mock_dry.return_value.stderr = (
                "error: failed to prepare transaction (could not satisfy dependencies)\n"
                ":: removing pacman breaks dependency 'pacman' required by base"
            )
            mock_dry.return_value.stdout = ""
            rep = analyze_uninstall(PackageInfo("pacman", "7.1", PackageSource.OFFICIAL))
            self.assertTrue(rep.has_dep_conflict)
            self.assertTrue(any("CRITICAL SYSTEM PACKAGE" in w for w in rep.warnings))

            dlg = ConflictWarningDialog(rep)
            self.assertFalse(dlg._proceed_btn.isEnabled())
            self.assertFalse(hasattr(dlg, "_force_rdd_chk"))
            self.assertNotEqual(dlg.uninstall_mode, "rdd")
            dlg.reject()

    def test_user_data_paths_false_positive_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for d in (".config/go", ".config/gtk", ".config/lib", ".config/vlc", ".var/app/org.videolan.VLC"):
                (home / d).mkdir(parents=True)
            with patch("pathlib.Path.home", return_value=home):
                self.assertEqual(find_user_data_paths(PackageInfo("go", "1.0", PackageSource.OFFICIAL)), [])
                self.assertEqual(find_user_data_paths(PackageInfo("gtk", "4.0", PackageSource.OFFICIAL)), [])
                self.assertEqual(find_user_data_paths(PackageInfo("lib", "1.0", PackageSource.OFFICIAL)), [])
                vlc = find_user_data_paths(PackageInfo("vlc", "3.0", PackageSource.OFFICIAL))
                self.assertEqual([p for p, _ in vlc], [home / ".config/vlc"])
                fp = find_user_data_paths(
                    PackageInfo("VLC", "3.0", PackageSource.FLATPAK, identifier="org.videolan.VLC")
                )
                self.assertEqual([p for p, _ in fp], [home / ".var/app/org.videolan.VLC"])

    def test_html_escaping_in_dialogs(self) -> None:
        u_dlg = UpdateAllDialog(None)
        u_dlg._on_news_ready(
            [ArchNewsItem("<script>alert(1)</script>", "javascript:alert(1)", datetime.now(timezone.utc))]
        )
        rendered = u_dlg.news_browser.toHtml()
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("javascript:", rendered)
        u_dlg.reject()

        i_dlg = InstallPackageDialog(SystemCapabilities())
        r = SearchResult("aur", "evil", "1.0", "<img src=x onerror=alert(1)>")
        i_dlg._render_details(r, {"URL": "javascript:alert(1)"}, False)
        det_html = i_dlg.detail_browser.toHtml()
        self.assertNotIn("<img", det_html)
        self.assertNotIn("href=\"javascript:", det_html)
        i_dlg.reject()

    def test_url_scheme_and_pkg_name_validation(self) -> None:
        self.assertTrue(is_safe_http_url("https://archlinux.org/"))
        self.assertTrue(is_safe_http_url("http://localhost:8080/"))
        self.assertFalse(is_safe_http_url("javascript:alert(1)"))
        self.assertFalse(is_safe_http_url("file:///etc/shadow"))
        self.assertFalse(is_safe_http_url("ftp://example.com"))

        self.assertTrue(is_valid_pkg_name("arch-pkg-manager"))
        self.assertFalse(is_valid_pkg_name(""))
        self.assertFalse(is_valid_pkg_name("-Syu"))
        self.assertFalse(is_valid_pkg_name("--noconfirm"))
        self.assertFalse(is_valid_pkg_name("foo; cat /etc/passwd"))

        rep = analyze_install("--noconfirm", 0, SystemCapabilities())
        self.assertTrue(rep.errors)

    def test_live_theme_switching(self) -> None:
        snapshot_system_theme(_APP)
        with patch("arch_pkg_manager.ui.main_window.save_theme"):
            win = MainWindow()
            win.show()
            _APP.processEvents()

            win._on_theme_changed("Dark")
            _APP.processEvents()
            self.assertLess(
                win.table.viewport().palette().color(QPalette.ColorRole.Base).lightness(),
                128,
            )
            self.assertIn("#141618", win.styleSheet())
            self.assertIn("#2a2e32", win._chips["All"].styleSheet())

            win._on_theme_changed("Light")
            _APP.processEvents()
            self.assertGreater(
                win.table.viewport().palette().color(QPalette.ColorRole.Base).lightness(),
                128,
            )
            self.assertGreater(
                win.search_box.palette().color(QPalette.ColorRole.Base).lightness(),
                128,
            )
            self.assertGreater(
                win.explicit_chk.palette().color(QPalette.ColorRole.Window).lightness(),
                128,
            )
            self.assertIn("#ffffff", win.styleSheet())
            self.assertIn("#fcfcfc", win._chips["All"].styleSheet())

            win._on_theme_changed("System")
            _APP.processEvents()

            win._on_theme_changed("Dark")
            _APP.processEvents()
            self.assertIn("#141618", win.styleSheet())
            win.close()


if __name__ == "__main__":
    unittest.main()
