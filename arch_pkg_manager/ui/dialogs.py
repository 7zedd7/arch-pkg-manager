"""Dialogs for pre-flight conflict warnings, package search/install, and maintenance."""

from __future__ import annotations

import html
from pathlib import Path
from PySide6.QtCore import QRectF, QSize, QStringListModel, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
)

from ..conflicts import PreflightReport
from ..detector import detect_system_profile
from ..icons import PackageIconResolver
from ..maintenance import (
    MaintenanceStatus,
    PacmanHistoryEntry,
    SearchResult,
    build_aur_cache_clean_cmd,
    clean_aur_cache_dirs,
    export_package_lists,
    fetch_aur_pkgbuild,
    fetch_package_details,
    find_pacnew_pacsave,
    get_maintenance_status,
    get_package_name_suggestions,
    read_pacman_history,
    search_repositories,
    stream_search_repositories,
)
from ..models import SystemCapabilities, format_bytes, is_safe_http_url
from ..runner import detach_qthread, privileged_cmd
from ..updates import ArchNewsItem, UpdateSummary, fetch_unread_arch_news


class ConflictWarningDialog(QDialog):
    """Modal warning shown before proceeding when conflicts, cascades, or uninstall options exist."""

    def __init__(self, report: PreflightReport, parent=None) -> None:
        super().__init__(parent)
        self.report = report
        self.setWindowTitle(f"Safety Check — {report.action.title()} '{report.target}'")
        self.resize(600, 440)

        layout = QVBoxLayout(self)

        header = QLabel(
            f"<b>Confirm <code>{report.action}</code> for <code>{report.target}</code>:</b>"
        )
        header.setWordWrap(True)
        layout.addWidget(header)

        if report.errors:
            err_title = QLabel(
                "<b style='color:#ff6b6b;'>Conflicts / Blocking Dependencies Detected:</b>"
            )
            layout.addWidget(err_title)
            err_list = QListWidget()
            for err in report.errors:
                err_list.addItem(err)
            layout.addWidget(err_list)

        if report.warnings:
            warn_title = QLabel("<b style='color:#feca57;'>Warnings:</b>")
            layout.addWidget(warn_title)
            warn_list = QListWidget()
            for warn in report.warnings:
                warn_list.addItem(warn)
            layout.addWidget(warn_list)

        if len(report.cascade_packages) > 1:
            cas_title = QLabel(
                f"<b>Packages that will be removed ({len(report.cascade_packages)}):</b>"
            )
            layout.addWidget(cas_title)
            cas_list = QListWidget()
            for item in report.cascade_packages:
                cas_list.addItem(item)
            layout.addWidget(cas_list)

        # --- Uninstall-only options ---
        self._remove_only_chk: QCheckBox | None = None
        self._data_list: QListWidget | None = None

        if report.action == "uninstall":
            if report.has_dep_conflict:
                block_lbl = QLabel(
                    "<b>Uninstall blocked:</b> Other installed packages depend on this "
                    "package. Remove or update those dependent packages first."
                )
                block_lbl.setWordWrap(True)
                layout.addWidget(block_lbl)
            elif report.can_remove_only_pkg:
                self._remove_only_chk = QCheckBox(
                    f"Uninstall '{report.target}' only without removing other packages (pacman -R)"
                )
                layout.addWidget(self._remove_only_chk)

            if report.user_data_paths and not report.has_dep_conflict:
                total_bytes = sum(sz for _, sz in report.user_data_paths)
                data_box = QGroupBox(
                    f"Optional: Delete User Data & Cache ({format_bytes(total_bytes)} total)"
                )
                data_layout = QVBoxLayout(data_box)
                warn_lbl = QLabel(
                    "<b>Warning:</b> Check individual folders below only if you want to "
                    "permanently erase personal settings, logins, and app data:"
                )
                warn_lbl.setWordWrap(True)
                data_layout.addWidget(warn_lbl)
                self._data_list = QListWidget()
                for path, sz in report.user_data_paths:
                    item = QListWidgetItem(f"{path}  ({format_bytes(sz)})")
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Unchecked)
                    item.setData(Qt.ItemDataRole.UserRole, path)
                    self._data_list.addItem(item)
                data_layout.addWidget(self._data_list)
                layout.addWidget(data_box)

        buttons = QDialogButtonBox(self)
        cancel_btn = buttons.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        self._proceed_btn = buttons.addButton(
            "Proceed" if not report.errors else "Proceed Anyway",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        if report.has_dep_conflict:
            self._proceed_btn.setEnabled(False)
            self._proceed_btn.setToolTip(
                "Blocked: other installed packages depend on this package."
            )

        cancel_btn.clicked.connect(self.reject)
        self._proceed_btn.clicked.connect(self.accept)
        layout.addWidget(buttons)

    @property
    def uninstall_mode(self) -> str:
        """Return 'r_only' or 'rns'."""
        if self._remove_only_chk and self._remove_only_chk.isChecked():
            return "r_only"
        return "rns"

    @property
    def selected_user_data_paths(self) -> list[Path]:
        """Return the exact user-data directories explicitly checked by the user."""
        if self._data_list is None:
            return []
        selected: list[Path] = []
        for i in range(self._data_list.count()):
            item = self._data_list.item(i)
            if item and item.checkState() == Qt.CheckState.Checked:
                p = item.data(Qt.ItemDataRole.UserRole)
                if isinstance(p, Path):
                    selected.append(p)
        return selected


class _SearchWorker(QThread):
    batch_ready = Signal(list, int)
    results_ready = Signal(list)

    def __init__(self, query: str, caps: SystemCapabilities, parent=None) -> None:
        super().__init__(parent)
        self.query = query
        self.caps = caps

    def run(self) -> None:
        results = stream_search_repositories(
            self.query,
            self.caps,
            lambda batch, total: self.batch_ready.emit(batch, total),
        )
        self.results_ready.emit(results)


class _SuggestionWorker(QThread):
    suggestions_ready = Signal(list)

    def run(self) -> None:
        self.suggestions_ready.emit(get_package_name_suggestions())


class _DetailWorker(QThread):
    details_ready = Signal(str, str, dict)

    def __init__(
        self, result: SearchResult, caps: SystemCapabilities, parent=None
    ) -> None:
        super().__init__(parent)
        self.result = result
        self.caps = caps

    def run(self) -> None:
        self.details_ready.emit(
            self.result.repo,
            self.result.name,
            fetch_package_details(self.result, self.caps),
        )


class _PkgbuildWorker(QThread):
    pkgbuild_ready = Signal(str, str, str)

    def __init__(self, repo: str, pkg_name: str, pkgbase: str, parent=None) -> None:
        super().__init__(parent)
        self.repo = repo
        self.pkg_name = pkg_name
        self.pkgbase = pkgbase

    def run(self) -> None:
        self.pkgbuild_ready.emit(
            self.repo, self.pkg_name, fetch_aur_pkgbuild(self.pkgbase)
        )


class SearchResultDelegate(QStyledItemDelegate):
    """Render clean, scannable two-line cards for search results."""

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        return QSize(option.rect.width(), 54)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index
    ) -> None:
        self.initStyleOption(option, index)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        style = option.widget.style() if option.widget else QApplication.style()
        bg_opt = QStyleOptionViewItem(option)
        bg_opt.text = ""
        bg_opt.icon = QIcon()
        style.drawControl(
            style.ControlElement.CE_ItemViewItem, bg_opt, painter, option.widget
        )

        r: SearchResult | None = index.data(Qt.ItemDataRole.UserRole + 1)
        icon: QIcon = index.data(Qt.ItemDataRole.DecorationRole)
        if r is None:
            painter.restore()
            return

        rect = option.rect.adjusted(10, 6, -10, -6)

        # 1. App icon (left)
        icon_size = 32
        if isinstance(icon, QIcon) and not icon.isNull():
            iy = rect.top() + (rect.height() - icon_size) // 2
            icon.paint(painter, rect.left(), iy, icon_size, icon_size)

        content_left = rect.left() + icon_size + 12
        content_right = rect.right()

        is_dark = option.palette.window().color().lightness() < 128

        # 2. Right-side pill badge (Source / Installed / Warning)
        if r.installed:
            badge_text = "Installed"
            badge_color = QColor("#51cf66" if is_dark else "#2b8a3e")
        elif r.repo == "aur":
            if "⚠" in r.compat:
                badge_text = "AUR · Out-of-Date" if "Out-of-Date" in r.compat else "AUR · Orphaned"
                badge_color = QColor("#fcc419" if is_dark else "#e67700")
            elif r.votes is not None:
                badge_text = f"AUR · ★ {r.votes}"
                badge_color = QColor("#ff922b" if is_dark else "#d9480f")
            else:
                badge_text = "AUR"
                badge_color = QColor("#ff922b" if is_dark else "#d9480f")
        elif r.repo == "flatpak":
            badge_text = "Flatpak"
            badge_color = QColor("#51cf66" if is_dark else "#2b8a3e")
        else:
            badge_text = "Official"
            badge_color = QColor("#4dabf7" if is_dark else "#1971c2")

        badge_font = QFont(option.font)
        badge_font.setPointSizeF(max(8.0, badge_font.pointSizeF() - 1.0))
        badge_font.setBold(True)
        painter.setFont(badge_font)
        fm_badge = painter.fontMetrics()
        bw = fm_badge.horizontalAdvance(badge_text) + 16
        bh = 20
        badge_rect = QRectF(content_right - bw, rect.top() + 1, bw, bh)

        bg = QColor(badge_color)
        bg.setAlpha(40 if is_dark else 28)
        border = QColor(badge_color)
        border.setAlpha(150)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(badge_rect, 8.0, 8.0)
        painter.setPen(badge_color.lighter(120) if is_dark else badge_color.darker(115))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

        # 3. Title + version (top left, stopping before badge)
        title_max_w = max(80, int(badge_rect.left() - content_left - 10))
        title_font = QFont(option.font)
        title_font.setBold(True)
        painter.setFont(title_font)
        fm_title = painter.fontMetrics()
        name_text = fm_title.elidedText(
            r.name, Qt.TextElideMode.ElideRight, title_max_w
        )
        painter.setPen(option.palette.text().color())
        painter.drawText(
            content_left, rect.top() + fm_title.ascent() + 1, name_text
        )

        muted_color = option.palette.color(QPalette.ColorRole.PlaceholderText)
        name_w = fm_title.horizontalAdvance(name_text)
        rem_w = title_max_w - name_w - 8
        if rem_w > 30 and r.version:
            ver_font = QFont(option.font)
            ver_font.setPointSizeF(max(8.0, ver_font.pointSizeF() - 1.0))
            painter.setFont(ver_font)
            fm_ver = painter.fontMetrics()
            ver_text = fm_ver.elidedText(r.version, Qt.TextElideMode.ElideRight, rem_w)
            painter.setPen(muted_color)
            painter.drawText(
                content_left + name_w + 8, rect.top() + fm_title.ascent() + 1, ver_text
            )

        # 4. Description (second line, muted & elided)
        desc_font = QFont(option.font)
        desc_font.setPointSizeF(max(8.5, desc_font.pointSizeF() - 0.5))
        painter.setFont(desc_font)
        fm_desc = painter.fontMetrics()
        desc = r.description or f"{r.repo} package"
        desc_elided = fm_desc.elidedText(
            desc, Qt.TextElideMode.ElideRight, content_right - content_left
        )
        painter.setPen(muted_color)
        painter.drawText(
            content_left, rect.bottom() - 3, desc_elided
        )

        # Subtle bottom divider using QPalette mid/alternateBase
        divider = option.palette.mid().color()
        divider.setAlpha(70)
        painter.setPen(QPen(divider, 1.0))
        painter.drawLine(content_left, option.rect.bottom(), rect.right(), option.rect.bottom())
        painter.restore()


class InstallPackageDialog(QDialog):
    """Search Official, AUR, and Flatpak repos with icons and compatibility status."""

    def __init__(
        self,
        caps: SystemCapabilities,
        icon_resolver: PackageIconResolver | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.caps = caps
        self._profile = detect_system_profile()
        self._icon_resolver = icon_resolver or PackageIconResolver()
        self._worker: _SearchWorker | None = None
        self._suggest_worker: _SuggestionWorker | None = None
        self._detail_worker: _DetailWorker | None = None
        self._pkgbuild_worker: _PkgbuildWorker | None = None
        self._selected_result: SearchResult | None = None
        self._just_selected = False
        self._selected_repo: str = ""
        self._selected_identifier: str = ""
        self.setWindowTitle("Search & Install Package")
        self.resize(900, 540)

        layout = QVBoxLayout(self)
        parts = ["Official"]
        if caps.active_aur_helper:
            parts.append(caps.active_aur_helper)
        if caps.flatpak:
            parts.append("Flatpak")
        muted_hex = self.palette().color(QPalette.ColorRole.PlaceholderText).name()
        label = QLabel(
            f"Search {' + '.join(parts)} repositories "
            f"<span style='color:{muted_hex};'>({self._profile.summary})</span>:"
        )
        layout.addWidget(label)

        self._search_debounce = QTimer(self)
        self._search_debounce.setSingleShot(True)
        self._search_debounce.setInterval(450)
        self._search_debounce.timeout.connect(self._run_search)

        search_row = QHBoxLayout()
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("e.g. btop, obs-studio, spotify, visual-studio-code-bin...")
        self.input_edit.returnPressed.connect(self._run_search)
        self.input_edit.textEdited.connect(self._on_text_edited)

        self._completer_model = QStringListModel(self)
        self._completer = QCompleter(self._completer_model, self)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.setMaxVisibleItems(12)
        self.input_edit.setCompleter(self._completer)
        search_row.addWidget(self.input_edit, stretch=1)

        self.search_btn = QPushButton("Search")
        self.search_btn.clicked.connect(self._run_search)
        search_row.addWidget(self.search_btn)
        layout.addLayout(search_row)

        # Quick keyword suggestion chips tailored to this system's DE, session, and GPU
        chip_row = QHBoxLayout()
        chip_row.setSpacing(6)
        chip_row.addWidget(QLabel(f"<span style='color:{muted_hex};'>For your system:</span>"))
        for kw in self._profile.suggested_keywords():
            chip = QPushButton(kw)
            chip.setStyleSheet(
                "QPushButton { padding: 3px 10px; border-radius: 10px; font-size: 9pt; "
                "border: 1px solid palette(mid); }"
                "QPushButton:hover { border-color: palette(highlight); }"
            )
            chip.clicked.connect(lambda _=False, k=kw: self._search_keyword(k))
            chip_row.addWidget(chip)
        chip_row.addStretch()
        layout.addLayout(chip_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.results_list = QListWidget()
        self.results_list.setItemDelegate(SearchResultDelegate(self.results_list))
        self.results_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.results_list.setStyleSheet(
            "QListWidget { border: 1px solid palette(mid); border-radius: 8px; }"
        )
        self.results_list.currentItemChanged.connect(self._on_item_selected)
        self.results_list.itemClicked.connect(self._on_item_clicked)
        splitter.addWidget(self.results_list)

        # Right-side package details panel (hidden until a result is clicked)
        self.detail_box = QGroupBox("Package Details")
        detail_layout = QVBoxLayout(self.detail_box)
        detail_head = QHBoxLayout()
        self.detail_icon = QLabel()
        self.detail_icon.setFixedSize(32, 32)
        detail_head.addWidget(self.detail_icon)
        self.detail_title = QLabel("<b>Click a package to view full details</b>")
        self.detail_title.setWordWrap(True)
        detail_head.addWidget(self.detail_title, stretch=1)
        close_detail_btn = QPushButton("✕")
        close_detail_btn.setFixedSize(22, 22)
        close_detail_btn.setToolTip("Close details")
        close_detail_btn.clicked.connect(self._close_details)
        detail_head.addWidget(close_detail_btn)
        detail_layout.addLayout(detail_head)

        self.detail_tabs = QTabWidget()
        self.detail_browser = QTextBrowser()
        self.detail_browser.setOpenExternalLinks(True)
        self.detail_browser.setStyleSheet(
            "QTextBrowser { border: none; background: transparent; }"
        )
        self.detail_tabs.addTab(self.detail_browser, "Details")

        self.pkgbuild_view = QPlainTextEdit()
        self.pkgbuild_view.setReadOnly(True)
        self.pkgbuild_view.setFont(QFont("monospace", 9))
        self.pkgbuild_tab_idx = self.detail_tabs.addTab(self.pkgbuild_view, "PKGBUILD")
        self.detail_tabs.setTabVisible(self.pkgbuild_tab_idx, False)

        detail_layout.addWidget(self.detail_tabs, stretch=1)

        self.install_btn = QPushButton("Install")
        self.install_btn.setStyleSheet(
            "QPushButton { background-color: #1971c2; color: white; font-weight: bold; padding: 6px 12px; border-radius: 6px; }"
            "QPushButton:hover { background-color: #1c7ed6; }"
        )
        self.install_btn.clicked.connect(self.accept)
        detail_layout.addWidget(self.install_btn)

        self.detail_box.setVisible(False)
        splitter.addWidget(self.detail_box)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, stretch=1)

        self.status_lbl = QLabel("")
        layout.addWidget(self.status_lbl)

        row = QHBoxLayout()
        row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(cancel_btn)
        layout.addLayout(row)

        self._load_suggestions()

    def _load_suggestions(self) -> None:
        self._suggest_worker = _SuggestionWorker(self)
        self._suggest_worker.suggestions_ready.connect(self._on_suggestions_ready)
        self._suggest_worker.start()

    def _on_suggestions_ready(self, names: list[str]) -> None:
        self._completer_model.setStringList(names)

    def _search_keyword(self, keyword: str) -> None:
        self.input_edit.setText(keyword)
        self._run_search()

    def _on_text_edited(self, text: str) -> None:
        if len(text.strip()) >= 3:
            self._search_debounce.start()
        else:
            self._search_debounce.stop()

    def _run_search(self) -> None:
        self._search_debounce.stop()
        q = self.input_edit.text().strip()
        if not q:
            return
        self.search_btn.setEnabled(False)
        self.status_lbl.setText(f"Searching for '{q}'...")
        self.results_list.clear()
        self.detail_box.setVisible(False)
        self._selected_repo = ""
        self._selected_identifier = ""
        self._worker = _SearchWorker(q, self.caps, self)
        self._worker.batch_ready.connect(self._on_batch_ready)
        self._worker.results_ready.connect(self._on_results)
        self._worker.start()

    def _append_results(self, results: list[SearchResult]) -> None:
        for r in results:
            icon = self._icon_resolver.icon_for_search(r.name, r.identifier, r.repo)
            item = QListWidgetItem(icon, "")
            item.setData(Qt.ItemDataRole.UserRole, (r.name, r.repo, r.identifier))
            item.setData(Qt.ItemDataRole.UserRole + 1, r)
            item.setToolTip(f"[{r.repo}] {r.name} {r.version}\n{r.compat}\n{r.description}")
            self.results_list.addItem(item)

    def _on_batch_ready(self, batch: list[SearchResult], total: int) -> None:
        self._append_results(batch)
        self.status_lbl.setText(
            f"Searching '{self.input_edit.text().strip()}'... Found {total} package(s)..."
        )

    def _on_results(self, results: list[SearchResult]) -> None:
        self.search_btn.setEnabled(True)
        self.status_lbl.setText(
            f"Found {len(results)} package(s) compatible with {self._profile.arch} ({self._profile.desktop})."
        )
        # If _on_results was called directly (e.g. tests) or to refresh AUR votes:
        if self.results_list.count() == 0 and results:
            self._append_results(results)
        else:
            for idx in range(min(self.results_list.count(), len(results))):
                item = self.results_list.item(idx)
                if item is not None:
                    item.setData(Qt.ItemDataRole.UserRole + 1, results[idx])
            self.results_list.viewport().update()

    def _close_details(self) -> None:
        self.results_list.clearSelection()
        self.results_list.setCurrentRow(-1)
        self.detail_box.setVisible(False)

    def _on_item_clicked(self, _item: QListWidgetItem) -> None:
        if self._just_selected:
            self._just_selected = False
            return
        if self.detail_box.isVisible():
            self._close_details()

    def _on_item_selected(self, current: QListWidgetItem | None) -> None:
        if current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole)
        r: SearchResult | None = current.data(Qt.ItemDataRole.UserRole + 1)
        if isinstance(data, tuple) and len(data) == 3:
            name, repo, identifier = data
            self.input_edit.setText(name)
            self._selected_repo = repo
            self._selected_identifier = identifier
        if r is None:
            return

        self._just_selected = True
        self._selected_result = r
        self.detail_box.setVisible(True)
        icon = self._icon_resolver.icon_for_search(r.name, r.identifier, r.repo)
        self.detail_icon.setPixmap(icon.pixmap(28, 28))
        self.detail_title.setText(
            f"<span style='font-size:12pt; font-weight:bold;'>{html.escape(r.name)}</span>"
            f"<br><span style='color:{self.palette().color(QPalette.ColorRole.PlaceholderText).name()};'>"
            f"{html.escape(r.repo)} · {html.escape(r.version)}</span>"
        )
        self._render_details(r, {}, loading=True)

        if self._detail_worker and self._detail_worker.isRunning():
            try:
                self._detail_worker.details_ready.disconnect(self._on_details_ready)
            except RuntimeError:
                pass
            detach_qthread(self._detail_worker, wait_ms=0)

        self._detail_worker = _DetailWorker(r, self.caps, self)
        self._detail_worker.details_ready.connect(self._on_details_ready)
        self._detail_worker.start()

        if r.repo == "aur":
            self.detail_tabs.setTabVisible(self.pkgbuild_tab_idx, True)
            self.pkgbuild_view.setPlainText("Fetching PKGBUILD from AUR...")
            if self._pkgbuild_worker and self._pkgbuild_worker.isRunning():
                try:
                    self._pkgbuild_worker.pkgbuild_ready.disconnect(self._on_pkgbuild_ready)
                except RuntimeError:
                    pass
                detach_qthread(self._pkgbuild_worker, wait_ms=0)
            self._pkgbuild_worker = _PkgbuildWorker(r.repo, r.name, r.pkgbase or r.name, self)
            self._pkgbuild_worker.pkgbuild_ready.connect(self._on_pkgbuild_ready)
            self._pkgbuild_worker.start()
        else:
            self.detail_tabs.setTabVisible(self.pkgbuild_tab_idx, False)

    def _on_pkgbuild_ready(self, repo: str, pkg_name: str, text: str) -> None:
        if (
            self._selected_result
            and self._selected_result.repo == repo
            and self._selected_result.name == pkg_name
        ):
            self.pkgbuild_view.setPlainText(text)

    def _on_details_ready(self, repo: str, pkg_name: str, fields: dict[str, str]) -> None:
        if (
            self._selected_result
            and self._selected_result.repo == repo
            and self._selected_result.name == pkg_name
        ):
            self._render_details(self._selected_result, fields, loading=False)

    def _render_details(
        self, r: SearchResult, fields: dict[str, str], loading: bool
    ) -> None:
        is_dark = self.palette().window().color().lightness() < 128
        muted_hex = self.palette().color(QPalette.ColorRole.PlaceholderText).name()
        divider_hex = self.palette().color(QPalette.ColorRole.Mid).name()
        link_hex = "#4dabf7" if is_dark else "#1971c2"
        warn_hex = "#fcc419" if is_dark else "#e67700"

        raw_url = (fields.get("URL") or fields.get("Homepage") or "").strip()
        if raw_url and raw_url != "None" and is_safe_http_url(raw_url):
            esc_url = html.escape(raw_url, quote=True)
            url_html = f"<a href='{esc_url}' style='color:{link_hex};'>{esc_url}</a>"
        elif raw_url and raw_url != "None":
            url_html = html.escape(raw_url)
        else:
            url_html = "—"

        rating_line = (
            f"<tr><td><b>AUR Rating:</b></td><td>★ {r.votes} votes (Pop {r.popularity:.1f})</td></tr>"
            if r.votes is not None and r.popularity is not None
            else ""
        )
        rows = [
            f"<tr><td><b>Compatibility:</b></td><td>{html.escape(r.compat or '—')}</td></tr>",
            f"<tr><td><b>Status:</b></td><td>{'Installed' if r.installed else 'Not installed'}</td></tr>",
            rating_line,
            f"<tr><td><b>Licenses:</b></td><td>{html.escape(fields.get('Licenses') or fields.get('License') or '—')}</td></tr>",
            f"<tr><td><b>Download Size:</b></td><td>{html.escape(fields.get('Download Size') or fields.get('Download') or '—')}</td></tr>",
            f"<tr><td><b>Installed Size:</b></td><td>{html.escape(fields.get('Installed Size') or fields.get('Installed') or '—')}</td></tr>",
            f"<tr><td><b>Packager/Maintainer:</b></td><td>{html.escape(fields.get('Packager') or fields.get('Maintainer') or '—')}</td></tr>",
            f"<tr><td><b>Homepage:</b></td><td>{url_html}</td></tr>",
        ]
        deps = html.escape(fields.get("Depends On") or "—")
        opt_raw = fields.get("Optional Deps") or ""
        opt = html.escape(opt_raw) if opt_raw and opt_raw != "None" else ""
        conflicts = html.escape(fields.get("Conflicts With") or "None")
        status_note = (
            f"<p style='color:{muted_hex};'><i>Fetching full repository metadata...</i></p>"
            if loading
            else ""
        )
        aur_warn = ""
        if r.repo == "aur":
            if "Out-of-Date" in r.compat:
                aur_warn = f"<p style='color:{warn_hex};'><b>Warning:</b> Flagged out-of-date on AUR.</p>"
            elif r.votes is not None and r.votes < 5:
                aur_warn = f"<p style='color:{warn_hex};'><b>Note:</b> Low AUR vote count—review PKGBUILD before installing.</p>"
        body_html = f"""
        <p>{html.escape(r.description or '—')}</p>
        {aur_warn}
        {status_note}
        <table cellspacing='3' cellpadding='2'>
          {''.join(rows)}
        </table>
        <hr style='border:0; border-top:1px solid {divider_hex};'>
        <p><b>Depends On</b><br><span style='color:{muted_hex};'>{deps}</span></p>
        {"<p><b>Optional Deps</b><br><span style='color:" + muted_hex + ";'>" + opt + "</span></p>" if opt else ""}
        <p><b>Conflicts With</b><br><span style='color:{muted_hex};'>{conflicts}</span></p>
        """
        self.detail_browser.setHtml(body_html)

    def _detach_worker(self) -> None:
        for attr, sig_name, sig_slot in (
            ("_worker", "batch_ready", self._on_batch_ready),
            ("_worker", "results_ready", self._on_results),
            ("_suggest_worker", "suggestions_ready", self._on_suggestions_ready),
            ("_detail_worker", "details_ready", self._on_details_ready),
            ("_pkgbuild_worker", "pkgbuild_ready", self._on_pkgbuild_ready),
        ):
            w = getattr(self, attr, None)
            if w and w.isRunning():
                try:
                    getattr(w, sig_name).disconnect(sig_slot)
                except RuntimeError:
                    pass
                detach_qthread(w, wait_ms=300)
            setattr(self, attr, None)

    def done(self, result: int) -> None:
        self._detach_worker()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._detach_worker()
        super().closeEvent(event)

    @property
    def package_name(self) -> str:
        return self.input_edit.text().strip()

    @property
    def selected_flatpak_id(self) -> str | None:
        if self._selected_repo == "flatpak" and self._selected_identifier:
            return self._selected_identifier
        return None


class MaintenanceDialog(QDialog):
    """Cache cleaner, package list exporter, and gated orphan package cleaner."""

    run_command_requested = Signal(list)

    def __init__(self, caps: SystemCapabilities, parent=None) -> None:
        super().__init__(parent)
        self.caps = caps
        self.setWindowTitle("System Maintenance & Cleanup")
        self.resize(560, 340)

        layout = QVBoxLayout(self)

        # --- Safe Option 1 & 2: Caches ---
        cache_box = QGroupBox("Package & Build Caches (100% Safe)")
        cache_layout = QVBoxLayout(cache_box)
        self.cache_lbl = QLabel("Scanning cache sizes...")
        cache_layout.addWidget(self.cache_lbl)
        cache_btns = QHBoxLayout()
        self.paccache_btn = QPushButton("Clean Pacman Cache (keep 2 versions)")
        self.paccache_btn.setEnabled(caps.paccache)
        self.paccache_btn.clicked.connect(self._clean_paccache)
        cache_btns.addWidget(self.paccache_btn)

        self.aur_cache_btn = QPushButton("Clean AUR Build Cache")
        self.aur_cache_btn.setEnabled(bool(caps.aur_helpers))
        self.aur_cache_btn.clicked.connect(self._clean_aur_cache)
        cache_btns.addWidget(self.aur_cache_btn)
        cache_layout.addLayout(cache_btns)
        layout.addWidget(cache_box)

        # --- Config Files (.pacnew / .pacsave) ---
        pacdiff_box = QGroupBox("Config Files (.pacnew / .pacsave under /etc)")
        pacdiff_layout = QVBoxLayout(pacdiff_box)
        self.pacdiff_lbl = QLabel("Scanning /etc for .pacnew / .pacsave files...")
        pacdiff_layout.addWidget(self.pacdiff_lbl)
        self.pacdiff_list = QListWidget()
        self.pacdiff_list.setMaximumHeight(90)
        self.pacdiff_list.setVisible(False)
        pacdiff_layout.addWidget(self.pacdiff_list)
        pacdiff_hint_row = QHBoxLayout()
        self.pacdiff_cmd_edit = QLineEdit("sudo pacdiff")
        self.pacdiff_cmd_edit.setReadOnly(True)
        pacdiff_hint_row.addWidget(self.pacdiff_cmd_edit, stretch=1)
        copy_pacdiff_btn = QPushButton("Copy Command")
        copy_pacdiff_btn.clicked.connect(
            lambda: QApplication.clipboard().setText(self.pacdiff_cmd_edit.text())
        )
        pacdiff_hint_row.addWidget(copy_pacdiff_btn)
        pacdiff_layout.addLayout(pacdiff_hint_row)
        layout.addWidget(pacdiff_box)

        # --- Gated 3rd Option: Orphans ---
        self.orphan_toggle_chk = QCheckBox(
            "Show Advanced: Unused Orphan Dependencies (Use with caution)"
        )
        self.orphan_toggle_chk.toggled.connect(self._on_orphan_toggle)
        layout.addWidget(self.orphan_toggle_chk)

        self.orphan_box = QGroupBox("Unused Orphan Dependencies (pacman -Qdtq)")
        orphan_layout = QVBoxLayout(self.orphan_box)
        self.orphan_list = QListWidget()
        orphan_layout.addWidget(self.orphan_list)
        self.clean_orphans_btn = QPushButton("Remove All Orphans")
        self.clean_orphans_btn.clicked.connect(self._clean_orphans)
        orphan_layout.addWidget(self.clean_orphans_btn)
        self.orphan_box.setVisible(False)
        layout.addWidget(self.orphan_box)

        # --- Export, History & Close ---
        bottom_row = QHBoxLayout()
        export_btn = QPushButton("Export Package Lists...")
        export_btn.clicked.connect(self._export_lists)
        bottom_row.addWidget(export_btn)
        history_btn = QPushButton("Pacman History...")
        history_btn.clicked.connect(self._open_history)
        bottom_row.addWidget(history_btn)
        bottom_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        bottom_row.addWidget(close_btn)
        layout.addLayout(bottom_row)

        self._status: MaintenanceStatus | None = None
        self._maint_worker: _MaintWorker | None = None
        self._refresh()

    def _on_orphan_toggle(self, checked: bool) -> None:
        if not checked:
            self.orphan_box.setVisible(False)
            self.resize(560, 260)
            return

        reply = QMessageBox.warning(
            self,
            "Warning — Orphan Package Removal",
            "Orphan packages are dependencies that no pacman/AUR app currently requires.\n\n"
            "Potential issues if you remove them:\n"
            "• Developer tools you use manually (e.g. go, clang, maven) may be listed here "
            "if they were originally installed as a dependency.\n"
            "• Custom scripts or manual apps outside pacman might rely on them.\n"
            "• AUR build-time tools (e.g. extra-cmake-modules) will need to be re-downloaded "
            "next time an AUR package updates.\n\n"
            "Do you want to view the orphan list?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self.orphan_toggle_chk.blockSignals(True)
            self.orphan_toggle_chk.setChecked(False)
            self.orphan_toggle_chk.blockSignals(False)
            return

        self.orphan_box.setVisible(True)
        self.resize(560, 460)

    def _refresh(self) -> None:
        self._maint_worker = _MaintWorker(self.caps, self)
        self._maint_worker.ready.connect(self._on_status_ready)
        self._maint_worker.start()

    def _on_status_ready(self, status: MaintenanceStatus, pacfiles: list[str]) -> None:
        self._status = status
        self.orphan_list.clear()
        if self._status.orphans:
            for pkg in self._status.orphans:
                self.orphan_list.addItem(pkg)
            self.clean_orphans_btn.setEnabled(True)
        else:
            self.orphan_list.addItem("No orphan packages found.")
            self.clean_orphans_btn.setEnabled(False)

        self.cache_lbl.setText(
            f"Pacman cache (/var/cache/pacman/pkg): "
            f"<b>{format_bytes(self._status.pacman_cache_bytes)}</b>  |  "
            f"AUR helper cache: <b>{format_bytes(self._status.aur_cache_bytes)}</b>"
        )

        self.pacdiff_list.clear()
        if pacfiles:
            self.pacdiff_lbl.setText(
                f"<b>{len(pacfiles)}</b> pending config file(s) found—review with <code>sudo pacdiff</code>:"
            )
            for p in pacfiles:
                self.pacdiff_list.addItem(p)
            self.pacdiff_list.setVisible(True)
        else:
            self.pacdiff_lbl.setText("No pending .pacnew or .pacsave files under /etc.")
            self.pacdiff_list.setVisible(False)

    def _open_history(self) -> None:
        HistoryDialog(self).exec()

    def done(self, result: int) -> None:
        if self._maint_worker and self._maint_worker.isRunning():
            try:
                self._maint_worker.ready.disconnect(self._on_status_ready)
            except RuntimeError:
                pass
            detach_qthread(self._maint_worker, wait_ms=300)
        super().done(result)

    def _clean_orphans(self) -> None:
        if not self._status or not self._status.orphans:
            return
        self.run_command_requested.emit(
            privileged_cmd(["pacman", "-Rns", *self._status.orphans])
        )
        self.accept()

    def _clean_paccache(self) -> None:
        self.run_command_requested.emit(privileged_cmd(["paccache", "-rk2"]))
        self.accept()

    def _clean_aur_cache(self) -> None:
        cmd = build_aur_cache_clean_cmd(self.caps)
        if cmd:
            self.run_command_requested.emit(cmd)
            self.accept()
            return
        freed = clean_aur_cache_dirs(self.caps)
        QMessageBox.information(
            self,
            "AUR Cache Cleaned",
            f"Removed AUR helper cache directories ({format_bytes(freed)} freed).",
        )
        self._refresh()

    def _export_lists(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Select Folder to Export pkglist.txt & aurlist.txt", str(Path.home())
        )
        if not folder:
            return
        off_path, aur_path = export_package_lists(Path(folder))
        QMessageBox.information(
            self,
            "Exported",
            f"Saved:\n• {off_path}\n• {aur_path}",
        )


class _MaintWorker(QThread):
    ready = Signal(object, list)

    def __init__(self, caps: SystemCapabilities, parent=None) -> None:
        super().__init__(parent)
        self.caps = caps

    def run(self) -> None:
        self.ready.emit(get_maintenance_status(self.caps), find_pacnew_pacsave())


class _NewsWorker(QThread):
    news_ready = Signal(list)

    def run(self) -> None:
        self.news_ready.emit(fetch_unread_arch_news())


class UpdateAllDialog(QDialog):
    """Confirm Update All while asynchronously checking Arch Linux News."""

    def __init__(self, summary: UpdateSummary | None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Confirm Update All")
        self.resize(580, 380)

        layout = QVBoxLayout(self)

        if summary is not None:
            aur_note = (
                "<br><span style='color:#e67700;'>Note: AUR packages are built from source "
                "(makepkg), which can use high CPU/RAM during compilation.</span>"
                if summary.aur
                else ""
            )
            counts_lbl = QLabel(
                f"<b>Pending updates:</b><br>"
                f"• Official: <b>{len(summary.official)}</b><br>"
                f"• AUR: <b>{len(summary.aur)}</b><br>"
                f"• Flatpak: <b>{len(summary.flatpak)}</b>"
                f"{aur_note}"
            )
        else:
            counts_lbl = QLabel(
                "<b>Run full system update</b> (Official + AUR + Flatpak)?"
            )
        counts_lbl.setWordWrap(True)
        layout.addWidget(counts_lbl)

        self.news_box = QGroupBox("Arch Linux News (Manual Intervention Check)")
        news_layout = QVBoxLayout(self.news_box)
        self.news_browser = QTextBrowser()
        self.news_browser.setOpenExternalLinks(True)
        self.news_browser.setHtml("<i>Checking archlinux.org/feeds/news/ ...</i>")
        news_layout.addWidget(self.news_browser)
        layout.addWidget(self.news_box, stretch=1)

        buttons = QDialogButtonBox(self)
        cancel_btn = buttons.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        proceed_btn = buttons.addButton(
            "Proceed with Update", QDialogButtonBox.ButtonRole.AcceptRole
        )
        cancel_btn.clicked.connect(self.reject)
        proceed_btn.clicked.connect(self.accept)
        layout.addWidget(buttons)

        self._news_worker = _NewsWorker(self)
        self._news_worker.news_ready.connect(self._on_news_ready)
        self._news_worker.start()

    def _on_news_ready(self, items: list[ArchNewsItem]) -> None:
        if not items:
            self.news_browser.setHtml(
                "<span>No unread Arch Linux News since your last full upgrade (or offline).</span>"
            )
            return
        lines = [
            "<p style='color:#e67700;'><b>Warning:</b> Arch News published since your last upgrade. "
            "Check for manual intervention steps before updating:</p><ul>"
        ]
        for it in items:
            date_s = html.escape(it.published.strftime("%Y-%m-%d"))
            title_s = html.escape(it.title)
            if is_safe_http_url(it.link):
                link_s = html.escape(it.link, quote=True)
                lines.append(f"<li><b>{date_s}</b> — <a href='{link_s}'>{title_s}</a></li>")
            else:
                lines.append(f"<li><b>{date_s}</b> — {title_s}</li>")
        lines.append("</ul>")
        self.news_browser.setHtml("".join(lines))

    def done(self, result: int) -> None:
        if self._news_worker and self._news_worker.isRunning():
            try:
                self._news_worker.news_ready.disconnect(self._on_news_ready)
            except RuntimeError:
                pass
            detach_qthread(self._news_worker, wait_ms=300)
        super().done(result)


class _HistoryWorker(QThread):
    ready = Signal(list)

    def run(self) -> None:
        self.ready.emit(read_pacman_history(limit=400))


class HistoryDialog(QDialog):
    """Searchable viewer for recent [ALPM] installed/upgraded/removed transactions."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Pacman Transaction History (/var/log/pacman.log)")
        self.resize(780, 500)
        self._entries: list[PacmanHistoryEntry] = []

        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter by package name or version...")
        self.search_edit.textChanged.connect(self._apply_filter)
        top.addWidget(self.search_edit, stretch=1)

        self.action_combo = QComboBox()
        self.action_combo.addItems(["All", "installed", "upgraded", "removed"])
        self.action_combo.currentTextChanged.connect(self._apply_filter)
        top.addWidget(self.action_combo)
        layout.addLayout(top)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Timestamp", "Action", "Package", "Details"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, stretch=1)

        close_row = QHBoxLayout()
        self.count_lbl = QLabel("Loading /var/log/pacman.log...")
        close_row.addWidget(self.count_lbl)
        close_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        close_row.addWidget(close_btn)
        layout.addLayout(close_row)

        self._worker = _HistoryWorker(self)
        self._worker.ready.connect(self._on_loaded)
        self._worker.start()

    def _on_loaded(self, entries: list[PacmanHistoryEntry]) -> None:
        self._entries = entries
        self._apply_filter()

    def _apply_filter(self) -> None:
        q = self.search_edit.text().strip().lower()
        act = self.action_combo.currentText()
        filtered = [
            e
            for e in self._entries
            if (act == "All" or e.action == act)
            and (not q or q in e.package.lower() or q in e.details.lower())
        ]
        self.table.setRowCount(len(filtered))
        for row, e in enumerate(filtered):
            self.table.setItem(row, 0, QTableWidgetItem(e.timestamp))
            self.table.setItem(row, 1, QTableWidgetItem(e.action))
            self.table.setItem(row, 2, QTableWidgetItem(e.package))
            self.table.setItem(row, 3, QTableWidgetItem(e.details))
        self.count_lbl.setText(f"Showing {len(filtered)} of {len(self._entries)} entries")

    def done(self, result: int) -> None:
        if self._worker and self._worker.isRunning():
            try:
                self._worker.ready.disconnect(self._on_loaded)
            except RuntimeError:
                pass
            detach_qthread(self._worker, wait_ms=300)
        super().done(result)
