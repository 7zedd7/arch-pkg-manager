"""Main window for Arch Package Manager."""

from __future__ import annotations

from collections import Counter
import html
from pathlib import Path
import shutil
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStatusBar,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..conflicts import (
    PACMAN_DB_LOCK,
    analyze_install,
    analyze_uninstall,
    analyze_update,
    find_user_data_paths,
    is_pacman_db_locked,
)
from ..detector import detect_capabilities
from ..icons import PackageIconResolver
from ..inventory import collect_all_packages
from ..models import (
    PackageInfo,
    PackageSource,
    SystemCapabilities,
    format_bytes,
    is_safe_http_url,
    is_valid_pkg_name,
)
from ..runner import (
    PtyCommandThread,
    detach_qthread,
    is_pacman_transaction_cmd,
    privileged_cmd,
)
from ..updates import UpdateSummary, apply_updates_to_packages, check_all_updates
from .dialogs import (
    ConflictWarningDialog,
    HistoryDialog,
    InstallPackageDialog,
    MaintenanceDialog,
    UpdateAllDialog,
)
from .theme import THEME_MODES, apply_theme, get_saved_theme, save_theme

COLUMNS = ("Name", "Source", "Installed", "Update", "Install Date", "Size", "Type")

_AUTO_UPDATE_SOURCES = frozenset(
    {PackageSource.OFFICIAL, PackageSource.AUR, PackageSource.FLATPAK}
)

_SOURCE_COLORS_DARK = {
    PackageSource.OFFICIAL: QColor("#4dabf7"),
    PackageSource.AUR: QColor("#ff922b"),
    PackageSource.FLATPAK: QColor("#51cf66"),
    PackageSource.SNAP: QColor("#fcc419"),
    PackageSource.APPIMAGE: QColor("#cc5de8"),
    PackageSource.PIPX: QColor("#20c997"),
    PackageSource.CARGO: QColor("#ff6b6b"),
    PackageSource.LOCAL: QColor("#adb5bd"),
}

_SOURCE_COLORS_LIGHT = {
    PackageSource.OFFICIAL: QColor("#1971c2"),
    PackageSource.AUR: QColor("#d9480f"),
    PackageSource.FLATPAK: QColor("#2b8a3e"),
    PackageSource.SNAP: QColor("#e67700"),
    PackageSource.APPIMAGE: QColor("#862e9c"),
    PackageSource.PIPX: QColor("#0ca678"),
    PackageSource.CARGO: QColor("#c92a2a"),
    PackageSource.LOCAL: QColor("#495057"),
}


class SourceBadgeDelegate(QStyledItemDelegate):
    """Draw a palette-aware compact colored type tag + muted repo name."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        self.initStyleOption(option, index)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        style = option.widget.style() if option.widget else QApplication.style()
        option_bg = QStyleOptionViewItem(option)
        option_bg.text = ""
        style.drawControl(style.ControlElement.CE_ItemViewItem, option_bg, painter, option.widget)

        raw_text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        is_dark = option.palette.window().color().lightness() < 128
        src_enum = index.data(Qt.ItemDataRole.UserRole + 1)
        palette_map = _SOURCE_COLORS_DARK if is_dark else _SOURCE_COLORS_LIGHT
        color = palette_map.get(src_enum, option.palette.text().color())

        if " · " in raw_text:
            tag_text, _, repo_text = raw_text.partition(" · ")
        else:
            tag_text, repo_text = raw_text, ""

        rect = QRectF(option.rect).adjusted(8, 0, -8, 0)

        tag_font = QFont(option.font)
        tag_font.setBold(True)
        tag_font.setPointSizeF(max(8.0, tag_font.pointSizeF() - 1.0))
        painter.setFont(tag_font)
        tag_rect = QRectF(rect.left(), rect.center().y() - 10.0, 58.0, 20.0)
        bg = QColor(color)
        bg.setAlpha(38 if is_dark else 26)
        border = QColor(color)
        border.setAlpha(135)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(tag_rect, 5.0, 5.0)
        painter.setPen(color.lighter(125) if is_dark else color.darker(115))
        painter.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, tag_text)

        if repo_text:
            repo_rect = QRectF(
                tag_rect.right() + 8.0,
                rect.top(),
                max(10.0, rect.right() - tag_rect.right() - 8.0),
                rect.height(),
            )
            painter.setFont(option.font)
            painter.setPen(option.palette.color(QPalette.ColorRole.PlaceholderText))
            elided = painter.fontMetrics().elidedText(
                repo_text, Qt.TextElideMode.ElideRight, int(repo_rect.width())
            )
            painter.drawText(
                repo_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided
            )

        painter.restore()


class InventoryWorker(QThread):
    loaded = Signal(list)

    def __init__(self, caps: SystemCapabilities, parent=None) -> None:
        super().__init__(parent)
        self.caps = caps

    def run(self) -> None:
        self.loaded.emit(collect_all_packages(self.caps))


class UpdateCheckWorker(QThread):
    checked = Signal(object)

    def __init__(self, caps: SystemCapabilities, parent=None) -> None:
        super().__init__(parent)
        self.caps = caps

    def run(self) -> None:
        self.checked.emit(check_all_updates(self.caps))


class _UserDataWorker(QThread):
    ready = Signal(str, list)

    def __init__(self, pkg: PackageInfo, parent=None) -> None:
        super().__init__(parent)
        self.pkg = pkg

    def run(self) -> None:
        self.ready.emit(self.pkg.name, find_user_data_paths(self.pkg))


class PackageTableModel(QAbstractTableModel):
    """Fast table model for 1,000+ installed packages."""

    def __init__(self, packages: list[PackageInfo] | None = None, parent=None) -> None:
        super().__init__(parent)
        self._packages: list[PackageInfo] = packages or []
        self._icon_resolver = PackageIconResolver()

    def set_packages(self, packages: list[PackageInfo]) -> None:
        self.beginResetModel()
        self._packages = packages
        self.endResetModel()

    def notify_updates_changed(self) -> None:
        """Notify views that column 3 (Available version) data/style changed."""
        if not self._packages:
            return
        top_left = self.index(0, 3)
        bottom_right = self.index(len(self._packages) - 1, 3)
        self.dataChanged.emit(
            top_left,
            bottom_right,
            [
                Qt.ItemDataRole.DisplayRole,
                Qt.ItemDataRole.ForegroundRole,
                Qt.ItemDataRole.FontRole,
                Qt.ItemDataRole.UserRole,
            ],
        )

    def package_at(self, row: int) -> PackageInfo | None:
        if 0 <= row < len(self._packages):
            return self._packages[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._packages)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        pkg = self._packages[index.row()]
        col = index.column()

        if role == Qt.ItemDataRole.DecorationRole and col == 0:
            return self._icon_resolver.icon_for(pkg)

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return pkg.name
            if col == 1:
                if pkg.repo_or_origin and pkg.repo_or_origin != pkg.source.value:
                    return f"{pkg.source.value} · {pkg.repo_or_origin}"
                return pkg.source.value
            if col == 2:
                return pkg.version
            if col == 3:
                if pkg.source not in _AUTO_UPDATE_SOURCES:
                    return "Manual / N/A"
                return f"→ {pkg.available_version}" if pkg.has_update else "—"
            if col == 4:
                return pkg.install_date_str
            if col == 5:
                return pkg.size_str
            if col == 6:
                return pkg.install_reason

        if role == Qt.ItemDataRole.UserRole + 1 and col == 1:
            return pkg.source

        if role == Qt.ItemDataRole.UserRole:
            if col == 4:
                return pkg.install_date.timestamp() if pkg.install_date else 0.0
            if col == 5:
                return pkg.size_bytes
            return self.data(index, Qt.ItemDataRole.DisplayRole)

        if role == Qt.ItemDataRole.ForegroundRole:
            is_dark = QApplication.palette().window().color().lightness() < 128
            if col == 1:
                return (_SOURCE_COLORS_DARK if is_dark else _SOURCE_COLORS_LIGHT).get(pkg.source)
            if col == 3 and pkg.has_update:
                return QColor("#51cf66" if is_dark else "#2b8a3e")
            if col == 3 and pkg.source not in _AUTO_UPDATE_SOURCES:
                return QApplication.palette().color(QPalette.ColorRole.PlaceholderText)

        if role == Qt.ItemDataRole.FontRole and col == 3 and pkg.has_update:
            font = QFont()
            font.setBold(True)
            return font

        return None


class PackageFilterProxy(QSortFilterProxyModel):
    """Filter by search text, source, explicit-only, and updates-only."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.search_text = ""
        self.source_filter: str = "All"
        self.explicit_only: bool = True
        self.updates_only: bool = False
        self.setSortRole(Qt.ItemDataRole.UserRole)

    def set_filters(
        self,
        search: str | None = None,
        source: str | None = None,
        explicit_only: bool | None = None,
        updates_only: bool | None = None,
    ) -> None:
        if search is not None:
            self.search_text = search.strip().lower()
        if source is not None:
            self.source_filter = source
        if explicit_only is not None:
            self.explicit_only = explicit_only
        if updates_only is not None:
            self.updates_only = updates_only
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model: PackageTableModel = self.sourceModel()  # type: ignore[assignment]
        pkg = model.package_at(source_row)
        if pkg is None:
            return False

        if self.explicit_only and pkg.install_reason == "Dependency":
            return False

        if self.updates_only and not pkg.has_update:
            return False

        if self.source_filter != "All" and pkg.source.value != self.source_filter:
            return False

        if self.search_text:
            haystack = f"{pkg.name} {pkg.description} {pkg.repo_or_origin}".lower()
            if self.search_text not in haystack:
                return False

        return True


class MainWindow(QMainWindow):
    """Primary application window."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Arch Package Manager")
        self.resize(1320, 820)

        self.caps = detect_capabilities()
        self._packages: list[PackageInfo] = []
        self._update_summary: UpdateSummary | None = None
        self._selected_pkg: PackageInfo | None = None
        self._just_selected = False
        self._pty_thread: PtyCommandThread | None = None
        self._inv_worker: InventoryWorker | None = None
        self._upd_worker: UpdateCheckWorker | None = None
        self._user_data_worker: _UserDataWorker | None = None
        self._user_data_cache: dict[str, list[tuple[Path, int]]] = {}
        self._pending_user_data_cleanup: list[Path] = []

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._on_filter_changed)

        self._build_ui()
        self._reload_inventory()

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)
        main_layout.setContentsMargins(12, 10, 12, 8)
        main_layout.setSpacing(10)

        # --- Top Toolbar ---
        top_bar = QHBoxLayout()

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Search installed software, descriptions, repos...")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(self._search_timer.start)
        top_bar.addWidget(self.search_box, stretch=3)

        self.source_combo = QComboBox()
        self.source_combo.addItem("All")
        for src in PackageSource:
            self.source_combo.addItem(src.value)
        self.source_combo.currentTextChanged.connect(self._on_filter_changed)
        top_bar.addWidget(self.source_combo)

        self.explicit_chk = QCheckBox("Explicit Only")
        self.explicit_chk.setChecked(True)
        self.explicit_chk.toggled.connect(self._on_filter_changed)
        top_bar.addWidget(self.explicit_chk)

        self.updates_chk = QCheckBox("Updates Only")
        self.updates_chk.toggled.connect(self._on_filter_changed)
        top_bar.addWidget(self.updates_chk)

        self.refresh_btn = QPushButton("Check Updates")
        self.refresh_btn.clicked.connect(self._check_updates)
        top_bar.addWidget(self.refresh_btn)

        self.update_all_btn = QPushButton("Update All")
        self.update_all_btn.clicked.connect(self._update_all)
        top_bar.addWidget(self.update_all_btn)

        self.install_btn = QPushButton("Install...")
        self.install_btn.clicked.connect(self._install_package)
        top_bar.addWidget(self.install_btn)

        self.maint_btn = QPushButton("Maintenance...")
        self.maint_btn.clicked.connect(self._open_maintenance)
        top_bar.addWidget(self.maint_btn)

        self.term_toggle_btn = QPushButton("Terminal")
        self.term_toggle_btn.setCheckable(True)
        self.term_toggle_btn.setChecked(False)
        self.term_toggle_btn.toggled.connect(self._toggle_terminal)
        top_bar.addWidget(self.term_toggle_btn)

        self.theme_combo = QComboBox()
        self.theme_combo.setToolTip("Switch application theme (System / Dark / Light)")
        self.theme_combo.addItems(THEME_MODES)
        self.theme_combo.setCurrentText(get_saved_theme())
        self.theme_combo.currentTextChanged.connect(self._on_theme_changed)
        top_bar.addWidget(self.theme_combo)

        main_layout.addLayout(top_bar)

        # --- Quick-Filter Summary Chips ---
        chip_bar = QHBoxLayout()
        chip_bar.setSpacing(6)
        self._chips: dict[str, QPushButton] = {}
        for key in ("All", "Official", "AUR", "Flatpak", "Updates"):
            btn = QPushButton(key)
            btn.setCheckable(True)
            btn.setChecked(key == "All")
            btn.clicked.connect(lambda _=False, k=key: self._on_chip_clicked(k))
            chip_bar.addWidget(btn)
            self._chips[key] = btn
        chip_bar.addStretch()
        main_layout.addLayout(chip_bar)

        # --- Missing checkupdates notice banner ---
        self.notice_banner = QFrame()
        self.notice_banner.setFrameShape(QFrame.Shape.StyledPanel)
        notice_layout = QHBoxLayout(self.notice_banner)
        notice_layout.setContentsMargins(6, 2, 6, 2)
        notice_lbl = QLabel(
            "<b>pacman-contrib</b> is not installed — official repo update checks are disabled. "
            "Install <code>pacman-contrib</code> to enable safe <code>checkupdates</code>."
        )
        notice_lbl.setWordWrap(True)
        notice_layout.addWidget(notice_lbl, stretch=1)
        dismiss_btn = QPushButton("Dismiss")
        dismiss_btn.clicked.connect(lambda: self.notice_banner.setVisible(False))
        notice_layout.addWidget(dismiss_btn)
        self.notice_banner.setVisible(not self.caps.checkupdates)
        main_layout.addWidget(self.notice_banner)

        # --- Middle Splitter: Table + Inspector ---
        v_splitter = QSplitter(Qt.Orientation.Vertical)
        h_splitter = QSplitter(Qt.Orientation.Horizontal)

        self.model = PackageTableModel()
        self.proxy = PackageFilterProxy()
        self.proxy.setSourceModel(self.model)

        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setIconSize(QSize(20, 20))
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(False)
        self.table.setItemDelegateForColumn(1, SourceBadgeDelegate(self.table))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_context_menu)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.clicked.connect(self._on_table_clicked)
        self.table.viewport().installEventFilter(self)
        h_splitter.addWidget(self.table)

        # --- Right Inspector (hidden until a package is clicked) ---
        self.inspector = QWidget()
        insp_layout = QVBoxLayout(self.inspector)
        insp_layout.setContentsMargins(8, 0, 0, 0)
        insp_layout.setSpacing(8)

        title_row = QHBoxLayout()
        self.detail_icon = QLabel()
        self.detail_icon.setFixedSize(32, 32)
        title_row.addWidget(self.detail_icon)
        self.detail_title = QLabel("<b>Select a package</b>")
        self.detail_title.setWordWrap(True)
        title_row.addWidget(self.detail_title, stretch=1)
        close_insp_btn = QPushButton("✕")
        close_insp_btn.setFixedSize(24, 24)
        close_insp_btn.setToolTip("Close details panel")
        close_insp_btn.clicked.connect(self._close_inspector)
        title_row.addWidget(close_insp_btn)
        insp_layout.addLayout(title_row)

        self.detail_meta = QTextBrowser()
        self.detail_meta.setOpenLinks(False)
        self.detail_meta.anchorClicked.connect(self._on_inspector_link_clicked)
        insp_layout.addWidget(self.detail_meta, stretch=1)

        btn_row = QHBoxLayout()
        self.pkg_update_btn = QPushButton("Update")
        self.pkg_update_btn.setEnabled(False)
        self.pkg_update_btn.clicked.connect(self._update_selected)
        btn_row.addWidget(self.pkg_update_btn)

        self.pkg_uninstall_btn = QPushButton("Uninstall")
        self.pkg_uninstall_btn.setEnabled(False)
        self.pkg_uninstall_btn.clicked.connect(self._uninstall_selected)
        btn_row.addWidget(self.pkg_uninstall_btn)
        insp_layout.addLayout(btn_row)

        self.inspector.setVisible(False)
        h_splitter.addWidget(self.inspector)
        h_splitter.setStretchFactor(0, 3)
        h_splitter.setStretchFactor(1, 1)
        h_splitter.splitterMoved.connect(lambda *_: self._balance_table_columns())
        v_splitter.addWidget(h_splitter)

        # --- Bottom Collapsible Terminal Drawer ---
        self.term_box = QWidget()
        term_layout = QVBoxLayout(self.term_box)
        term_header = QHBoxLayout()
        term_header.addWidget(QLabel("<b>Command Output (Interactive PTY)</b>"))
        term_header.addStretch()
        self.stop_cmd_btn = QPushButton("Stop")
        self.stop_cmd_btn.setEnabled(False)
        self.stop_cmd_btn.clicked.connect(self._stop_running_command)
        term_header.addWidget(self.stop_cmd_btn)
        term_layout.addLayout(term_header)

        self.terminal_out = QPlainTextEdit()
        self.terminal_out.setReadOnly(True)
        self.terminal_out.setMaximumBlockCount(5000)
        self.terminal_out.setFont(QFont("monospace", 9))
        term_layout.addWidget(self.terminal_out)

        in_row = QHBoxLayout()
        self.terminal_in = QLineEdit()
        self.terminal_in.setPlaceholderText(
            "Type input here (e.g. sudo password or y/n) and press Enter..."
        )
        self.terminal_in.returnPressed.connect(self._send_terminal_input)
        in_row.addWidget(self.terminal_in)
        term_layout.addLayout(in_row)

        self.term_box.setVisible(False)
        v_splitter.addWidget(self.term_box)
        v_splitter.setStretchFactor(0, 3)
        v_splitter.setStretchFactor(1, 1)
        main_layout.addWidget(v_splitter)

        # --- Status Bar ---
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        aur_str = self.caps.active_aur_helper or "none"
        self.status_bar.showMessage(
            f"Detected AUR helper: {aur_str} | Flatpak: {'yes' if self.caps.flatpak else 'no'}"
        )
        init_pal = QApplication.palette()
        self._apply_theme_styles(
            init_pal, init_pal.color(QPalette.ColorRole.Window).lightness() < 128
        )

    def _clear_custom_stylesheets(self) -> None:
        self.setStyleSheet("")
        self.update_all_btn.setStyleSheet("")
        self.notice_banner.setStyleSheet("")
        self.detail_meta.setStyleSheet("")
        self.pkg_update_btn.setStyleSheet("")
        self.pkg_uninstall_btn.setStyleSheet("")
        for btn in self._chips.values():
            btn.setStyleSheet("")

    def _apply_theme_styles(self, palette: QPalette, is_dark: bool) -> None:
        win_bg = palette.color(QPalette.ColorRole.Window).name()
        win_fg = palette.color(QPalette.ColorRole.WindowText).name()
        base_bg = palette.color(QPalette.ColorRole.Base).name()
        alt_bg = palette.color(QPalette.ColorRole.AlternateBase).name()
        text_fg = palette.color(QPalette.ColorRole.Text).name()
        btn_bg = palette.color(QPalette.ColorRole.Button).name()
        btn_fg = palette.color(QPalette.ColorRole.ButtonText).name()
        mid_hex = palette.color(QPalette.ColorRole.Mid).name()
        hl_bg = palette.color(QPalette.ColorRole.Highlight).name()
        hl_fg = palette.color(QPalette.ColorRole.HighlightedText).name()

        self.setStyleSheet(
            f"""
            QMainWindow {{
                background-color: {win_bg};
                color: {win_fg};
            }}
            QLabel, QCheckBox {{
                color: {win_fg};
            }}
            QLineEdit, QComboBox {{
                background-color: {base_bg};
                color: {text_fg};
                border: 1px solid {mid_hex};
                padding: 5px 10px;
                border-radius: 6px;
            }}
            QPushButton {{
                background-color: {btn_bg};
                color: {btn_fg};
                border: 1px solid {mid_hex};
                padding: 5px 10px;
                border-radius: 6px;
            }}
            QTableView {{
                background-color: {base_bg};
                alternate-background-color: {alt_bg};
                color: {text_fg};
                border: 1px solid {mid_hex};
                border-radius: 8px;
                selection-background-color: {hl_bg};
                selection-color: {hl_fg};
            }}
            QHeaderView::section {{
                background-color: {win_bg};
                color: {win_fg};
                padding: 6px 8px;
                border: none;
                border-bottom: 1px solid {mid_hex};
                font-weight: bold;
            }}
            QStatusBar {{
                background-color: {win_bg};
                color: {win_fg};
            }}
            """
        )

        accent = "#1971c2" if is_dark else "#1c7ed6"
        accent_hover = "#1c7ed6" if is_dark else "#1971c2"
        self.update_all_btn.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: white; border: none; "
            f"font-weight: bold; padding: 5px 12px; border-radius: 6px; }}"
            f"QPushButton:hover {{ background-color: {accent_hover}; }}"
        )

        chip_qss = (
            f"QPushButton {{ background-color: {btn_bg}; color: {btn_fg}; "
            f"border: 1px solid {mid_hex}; padding: 3px 10px; border-radius: 10px; }}"
            f"QPushButton:checked {{ background-color: {accent}; color: white; "
            f"border: 1px solid {accent}; font-weight: bold; }}"
        )
        for btn in self._chips.values():
            btn.setStyleSheet(chip_qss)

        self.notice_banner.setStyleSheet(
            f"QFrame {{ background-color: {alt_bg}; border: 1px solid {mid_hex}; "
            f"border-radius: 6px; padding: 4px 8px; }}"
        )
        self.detail_meta.setStyleSheet(
            f"QTextBrowser {{ background-color: {base_bg}; color: {text_fg}; "
            f"border: 1px solid {mid_hex}; border-radius: 8px; padding: 8px; }}"
        )
        self.pkg_update_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #2f9e44; color: white; border: none; "
            "font-weight: bold; padding: 6px; border-radius: 6px; }"
        )
        self.pkg_uninstall_btn.setStyleSheet(
            "QPushButton:enabled { background-color: #c92a2a; color: white; border: none; "
            "font-weight: bold; padding: 6px; border-radius: 6px; }"
        )

    def _toggle_terminal(self, visible: bool) -> None:
        self.term_box.setVisible(visible)

    def _on_theme_changed(self, mode: str) -> None:
        save_theme(mode)
        self._clear_custom_stylesheets()
        app = QApplication.instance()
        if isinstance(app, QApplication):
            palette, is_dark = apply_theme(app, mode)
        else:
            palette = self.palette()
            is_dark = palette.color(QPalette.ColorRole.Window).lightness() < 128
        self._apply_theme_styles(palette, is_dark)
        self.table.viewport().update()
        self.table.horizontalHeader().viewport().update()
        if self._selected_pkg and self.inspector.isVisible():
            self._render_inspector(
                self._selected_pkg, self._user_data_cache.get(self._selected_pkg.name)
            )

    def _on_chip_clicked(self, key: str) -> None:
        for k, btn in self._chips.items():
            btn.setChecked(k == key)
        if key == "Updates":
            self.updates_chk.setChecked(True)
            self.source_combo.setCurrentText("All")
        else:
            self.updates_chk.setChecked(False)
            self.source_combo.setCurrentText(key)

    def _refresh_chips(self) -> None:
        counts = Counter(p.source.value for p in self._packages)
        upd = sum(1 for p in self._packages if p.has_update)
        self._chips["All"].setText(f"All ({len(self._packages)})")
        self._chips["Official"].setText(f"Official ({counts.get('Official', 0)})")
        self._chips["AUR"].setText(f"AUR ({counts.get('AUR', 0)})")
        self._chips["Flatpak"].setText(f"Flatpak ({counts.get('Flatpak', 0)})")
        self._chips["Updates"].setText(f"Updates ({upd})")

    def _on_filter_changed(self) -> None:
        self.proxy.set_filters(
            search=self.search_box.text(),
            source=self.source_combo.currentText(),
            explicit_only=self.explicit_chk.isChecked(),
            updates_only=self.updates_chk.isChecked(),
        )
        self._update_status_counts()
        QTimer.singleShot(0, self._balance_table_columns)

    def _update_status_counts(self) -> None:
        shown = self.proxy.rowCount()
        total = len(self._packages)
        upd = sum(1 for p in self._packages if p.has_update)
        aur_str = self.caps.active_aur_helper or "none"
        self.status_bar.showMessage(
            f"Showing {shown} / {total} packages | Updates available: {upd} | "
            f"AUR helper: {aur_str}"
        )

    def _reload_inventory(self) -> None:
        self.status_bar.showMessage("Loading installed packages...")
        self._inv_worker = InventoryWorker(self.caps, self)
        self._inv_worker.loaded.connect(self._on_inventory_loaded)
        self._inv_worker.start()

    def _on_inventory_loaded(self, packages: list[PackageInfo]) -> None:
        self._packages = packages
        if self._update_summary:
            apply_updates_to_packages(self._packages, self._update_summary)
        self.model.set_packages(self._packages)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self._refresh_chips()
        self._update_status_counts()
        QTimer.singleShot(0, self._balance_table_columns)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.table.viewport() and event.type() == QEvent.Type.Resize:
            QTimer.singleShot(0, self._balance_table_columns)
        return super().eventFilter(watched, event)

    def _balance_table_columns(self) -> None:
        """Keep Name readable on narrow screens and prevent spurious horizontal scroll."""
        avail = self.table.viewport().width()
        if avail <= 0:
            return
        # Dynamically hide Type (<820 px) and Install Date (<680 px) so Name stays readable
        self.table.setColumnHidden(6, avail < 820)
        self.table.setColumnHidden(4, avail < 680)

        fixed = sum(
            self.table.columnWidth(c)
            for c in (3, 4, 5, 6)
            if not self.table.isColumnHidden(c)
        )
        target_flex = avail - fixed - 2
        min_w0, min_w1, min_w2 = 160, 140, 100
        if target_flex >= (min_w0 + min_w1 + min_w2):
            w1 = max(min_w1, int(target_flex * 0.34))
            w2 = max(min_w2, int(target_flex * 0.22))
            w0 = max(min_w0, target_flex - w1 - w2)
        else:
            w0, w1, w2 = min_w0, min_w1, min_w2
        self.table.setColumnWidth(0, w0)
        self.table.setColumnWidth(1, w1)
        self.table.setColumnWidth(2, w2)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._balance_table_columns()

    def _check_updates(self) -> None:
        self.refresh_btn.setEnabled(False)
        self.status_bar.showMessage("Checking Official, AUR, and Flatpak updates concurrently...")
        self._upd_worker = UpdateCheckWorker(self.caps, self)
        self._upd_worker.checked.connect(self._on_updates_checked)
        self._upd_worker.start()

    def _on_updates_checked(self, summary: UpdateSummary) -> None:
        self.refresh_btn.setEnabled(True)
        self._update_summary = summary
        apply_updates_to_packages(self._packages, summary)
        self.model.notify_updates_changed()
        if self.proxy.updates_only:
            self.proxy.invalidateFilter()
        self._refresh_chips()
        self._update_status_counts()
        self._on_selection_changed()
        if summary.errors:
            self.terminal_out.appendPlainText(
                "[Update Check Warnings]\n" + "\n".join(summary.errors) + "\n"
            )

    def _close_inspector(self) -> None:
        self.table.clearSelection()
        self.inspector.setVisible(False)
        QTimer.singleShot(0, self._balance_table_columns)

    def _on_table_clicked(self, _index: QModelIndex) -> None:
        if self._just_selected:
            self._just_selected = False
            return
        if self.inspector.isVisible():
            self._close_inspector()

    def _on_selection_changed(self) -> None:
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            self._selected_pkg = None
            self.pkg_update_btn.setEnabled(False)
            self.pkg_uninstall_btn.setEnabled(False)
            self.inspector.setVisible(False)
            QTimer.singleShot(0, self._balance_table_columns)
            return
        src_idx = self.proxy.mapToSource(indexes[0])
        pkg = self.model.package_at(src_idx.row())
        self._selected_pkg = pkg
        if pkg is None:
            self.inspector.setVisible(False)
            QTimer.singleShot(0, self._balance_table_columns)
            return
        self._just_selected = True
        self.inspector.setVisible(True)
        QTimer.singleShot(0, self._balance_table_columns)

        self._render_inspector(pkg, self._user_data_cache.get(pkg.name))
        if pkg.name not in self._user_data_cache:
            if self._user_data_worker and self._user_data_worker.isRunning():
                try:
                    self._user_data_worker.ready.disconnect(self._on_user_data_ready)
                except RuntimeError:
                    pass
            self._user_data_worker = _UserDataWorker(pkg, self)
            self._user_data_worker.ready.connect(self._on_user_data_ready)
            self._user_data_worker.start()

    def _on_user_data_ready(self, pkg_name: str, paths: list[tuple[Path, int]]) -> None:
        self._user_data_cache[pkg_name] = paths
        if self._selected_pkg and self._selected_pkg.name == pkg_name and self.inspector.isVisible():
            self._render_inspector(self._selected_pkg, paths)

    def _render_inspector(
        self, pkg: PackageInfo, user_paths: list[tuple[Path, int]] | None
    ) -> None:
        is_dark = self.palette().window().color().lightness() < 128
        muted_hex = self.palette().color(QPalette.ColorRole.PlaceholderText).name()
        divider_hex = self.palette().color(QPalette.ColorRole.Mid).name()
        link_hex = "#4dabf7" if is_dark else "#1971c2"
        upd_hex = "#51cf66" if is_dark else "#2b8a3e"

        icon = self.model._icon_resolver.icon_for(pkg)
        self.detail_icon.setPixmap(icon.pixmap(28, 28))
        self.detail_title.setText(
            f"<span style='font-size:14pt; font-weight:bold;'>{html.escape(pkg.name)}</span>"
            f"<br><span style='color:{muted_hex};'>{html.escape(pkg.source.value)} · {html.escape(pkg.repo_or_origin)}</span>"
        )
        if pkg.source not in _AUTO_UPDATE_SOURCES:
            avail_html = f"<span style='color:{muted_hex};'>Manual / N/A</span>"
        elif pkg.has_update:
            avail_html = (
                f"<span style='color:{upd_hex}; font-weight:bold;'>"
                f"{html.escape(pkg.available_version or '')}</span>"
            )
        else:
            avail_html = f"<span style='color:{muted_hex};'>Up to date</span>"
        if pkg.url and is_safe_http_url(pkg.url):
            esc_url = html.escape(pkg.url, quote=True)
            url_html = f"<a href='{esc_url}' style='color:{link_hex};'>{esc_url}</a>"
        elif pkg.url:
            url_html = html.escape(pkg.url)
        else:
            url_html = "—"
        if user_paths is None:
            user_data_str = f"<span style='color:{muted_hex};'>Calculating...</span>"
            total_str = html.escape(pkg.size_str)
        else:
            user_data_bytes = sum(sz for _, sz in user_paths)
            total_bytes = pkg.size_bytes + user_data_bytes
            user_data_str = (
                f"{format_bytes(user_data_bytes)} ({len(user_paths)} folder{'s' if len(user_paths) != 1 else ''})"
                if user_paths
                else "None"
            )
            total_str = format_bytes(total_bytes) if total_bytes > 0 else "—"

        deps = html.escape(", ".join(pkg.depends_on[:25]) or "None")
        reqs = html.escape(", ".join(pkg.required_by[:25]) or "None")
        if pkg.optional_deps:
            opt_lines = ["<ul style='margin:4px 0; padding-left:16px;'>"]
            for opt in pkg.optional_deps[:25]:
                opt_name_esc = html.escape(opt.name)
                desc_part = f": {html.escape(opt.description)}" if opt.description else ""
                if opt.installed:
                    opt_lines.append(
                        f"<li><b>{opt_name_esc}</b>{desc_part} "
                        f"<span style='color:{upd_hex};'>[installed]</span></li>"
                    )
                elif is_valid_pkg_name(opt.name):
                    opt_lines.append(
                        f"<li><b>{opt_name_esc}</b>{desc_part} "
                        f"<a href='install:{html.escape(opt.name, quote=True)}' style='color:{link_hex};'>[Install]</a></li>"
                    )
                else:
                    opt_lines.append(f"<li><b>{opt_name_esc}</b>{desc_part}</li>")
            opt_lines.append("</ul>")
            opt_html = "".join(opt_lines)
        else:
            opt_html = f"<span style='color:{muted_hex};'>None</span>"

        body_html = f"""
        <table cellspacing='4' cellpadding='2'>
          <tr><td><b>Installed:</b></td><td>{html.escape(pkg.version)}</td></tr>
          <tr><td><b>Update:</b></td><td>{avail_html}</td></tr>
          <tr><td><b>Install Date:</b></td><td>{html.escape(pkg.install_date_str)}</td></tr>
          <tr><td><b>Type:</b></td><td>{html.escape(pkg.install_reason)}</td></tr>
          <tr><td><b>App Size:</b></td><td>{html.escape(pkg.size_str)}</td></tr>
          <tr><td><b>User Data:</b></td><td>{user_data_str}</td></tr>
          <tr><td><b>Total Size:</b></td><td><b>{total_str}</b></td></tr>
          <tr><td><b>Homepage:</b></td><td>{url_html}</td></tr>
        </table>
        <hr style='border:0; border-top:1px solid {divider_hex};'>
        <p><b>Description</b><br>{html.escape(pkg.description or '—')}</p>
        <p><b>Depends On ({len(pkg.depends_on)})</b><br><span style='color:{muted_hex};'>{deps}</span></p>
        <p><b>Optional Deps ({len(pkg.optional_deps)})</b><br>{opt_html}</p>
        <p><b>Required By ({len(pkg.required_by)})</b><br><span style='color:{muted_hex};'>{reqs}</span></p>
        """
        self.detail_meta.setHtml(body_html)
        self.pkg_update_btn.setEnabled(pkg.has_update)
        self.pkg_uninstall_btn.setEnabled(True)

    def _on_inspector_link_clicked(self, url: QUrl) -> None:
        if url.scheme() == "install":
            pkg_name = (url.path().lstrip("/") or url.host()).strip()
            if is_valid_pkg_name(pkg_name):
                self._install_package_by_name(pkg_name)
            else:
                QMessageBox.warning(self, "Invalid Package", f"Invalid package name: '{pkg_name}'")
        elif url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def _show_table_context_menu(self, pos) -> None:
        idx = self.table.indexAt(pos)
        if not idx.isValid():
            return
        self.table.selectRow(idx.row())
        pkg = self._selected_pkg
        if not pkg:
            return

        menu = QMenu(self)
        if pkg.has_update:
            act_upd = QAction(f"Update {pkg.name}", self)
            act_upd.triggered.connect(self._update_selected)
            menu.addAction(act_upd)

        act_uninst = QAction(f"Uninstall {pkg.name}", self)
        act_uninst.triggered.connect(self._uninstall_selected)
        menu.addAction(act_uninst)

        menu.addSeparator()
        act_copy = QAction("Copy Package Name", self)
        act_copy.triggered.connect(
            lambda: QApplication.clipboard().setText(pkg.name)
        )
        menu.addAction(act_copy)

        if pkg.url and is_safe_http_url(pkg.url):
            act_url = QAction("Open Homepage", self)
            act_url.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(pkg.url)))
            menu.addAction(act_url)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _confirm_preflight(self, report) -> bool:
        if report.has_issues or report.requires_confirmation:
            dlg = ConflictWarningDialog(report, self)
            return dlg.exec() == ConflictWarningDialog.DialogCode.Accepted
        return True

    def _check_pacman_lock(self) -> bool:
        """Warn and block pacman transactions when /var/lib/pacman/db.lck exists."""
        if not is_pacman_db_locked():
            return True
        QMessageBox.warning(
            self,
            "Pacman Database Locked",
            f"<code>{PACMAN_DB_LOCK}</code> currently exists, which means another "
            "pacman/AUR transaction is running (or a previous one crashed).\n\n"
            "Before removing a stale lock:\n"
            "1. Verify no pacman/paru/yay process is active:\n"
            "   ps aux | grep -E 'pacman|paru|yay'\n"
            "   fuser /var/lib/pacman/db.lck\n"
            "2. Only if no process is running, remove the stale lock manually:\n"
            "   sudo rm /var/lib/pacman/db.lck",
        )
        return False

    def _run_in_pty(self, cmd: list[str]) -> None:
        if self._pty_thread and self._pty_thread.isRunning():
            QMessageBox.warning(
                self, "Busy", "Another package operation is already running."
            )
            return
        is_tx = is_pacman_transaction_cmd(cmd)
        if is_tx and not self._check_pacman_lock():
            return
        self.term_toggle_btn.setChecked(True)
        self.terminal_out.appendPlainText(f"\n$ {' '.join(cmd)}\n")
        self._pty_thread = PtyCommandThread(cmd, is_pacman_transaction=is_tx, parent=self)
        self.stop_cmd_btn.setEnabled(not is_tx)
        self.stop_cmd_btn.setToolTip(
            "Active pacman transaction cannot be killed safely"
            if is_tx
            else "Terminate running command"
        )
        self._pty_thread.output_received.connect(self._append_terminal)
        self._pty_thread.password_prompted.connect(self._on_password_prompt)
        self._pty_thread.finished_with_code.connect(self._on_pty_finished)
        self._pty_thread.start()

    def _append_terminal(self, text: str) -> None:
        self.terminal_out.insertPlainText(text)
        sb = self.terminal_out.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_password_prompt(self, is_password: bool) -> None:
        self.terminal_in.setEchoMode(
            QLineEdit.EchoMode.Password if is_password else QLineEdit.EchoMode.Normal
        )
        if is_password:
            self.terminal_in.setFocus()

    def _send_terminal_input(self) -> None:
        if self._pty_thread and self._pty_thread.isRunning():
            text = self.terminal_in.text()
            self.terminal_in.clear()
            self.terminal_in.setEchoMode(QLineEdit.EchoMode.Normal)
            self._pty_thread.send_input(text)

    def _stop_running_command(self) -> None:
        if self._pty_thread and self._pty_thread.isRunning():
            if self._pty_thread.is_pacman_transaction:
                return
            self.stop_cmd_btn.setEnabled(False)
            self.terminal_out.appendPlainText("\n[Stopping command...]\n")
            self._pty_thread.terminate_process()

    def _on_pty_finished(self, code: int) -> None:
        self.stop_cmd_btn.setEnabled(False)
        self.terminal_in.setEchoMode(QLineEdit.EchoMode.Normal)
        self.terminal_out.appendPlainText(f"\n[Finished with exit code {code}]\n")
        if code == 0 and self._pending_user_data_cleanup:
            for folder in self._pending_user_data_cleanup:
                try:
                    if folder.is_dir():
                        shutil.rmtree(folder)
                    elif folder.exists():
                        folder.unlink()
                    self.terminal_out.appendPlainText(f"[Deleted user data] {folder}\n")
                except OSError as exc:
                    self.terminal_out.appendPlainText(
                        f"[Failed to delete {folder}] {exc}\n"
                    )
        self._pending_user_data_cleanup = []
        self._reload_inventory()
        if self._update_summary is not None:
            self._check_updates()

    def _update_all(self) -> None:
        if self._update_summary is not None and self._update_summary.total_count == 0:
            QMessageBox.information(
                self, "Up to Date", "All Official, AUR, and Flatpak packages are already up to date."
            )
            return

        dlg = UpdateAllDialog(self._update_summary, self)
        if dlg.exec() != UpdateAllDialog.DialogCode.Accepted:
            return

        parts: list[str] = []
        if self.caps.active_aur_helper:
            parts.append(f"{self.caps.active_aur_helper} -Syu")
        else:
            parts.append(" ".join(privileged_cmd(["pacman", "-Syu"])))
        if self.caps.flatpak:
            parts.append("flatpak update -y")
        self._run_in_pty(["bash", "-lc", " && ".join(parts)])

    def _update_selected(self) -> None:
        pkg = self._selected_pkg
        if not pkg:
            return
        pending_off = len(self._update_summary.official) if self._update_summary else 0
        report = analyze_update(pkg, pending_off, self.caps)
        if not self._confirm_preflight(report):
            return

        if pkg.source == PackageSource.OFFICIAL:
            cmd = (
                [self.caps.active_aur_helper, "-Syu"]
                if self.caps.active_aur_helper
                else privileged_cmd(["pacman", "-Syu"])
            )
            self._run_in_pty(cmd)
        elif pkg.source == PackageSource.AUR and self.caps.active_aur_helper:
            self._run_in_pty([self.caps.active_aur_helper, "-S", pkg.name])
        elif pkg.source == PackageSource.FLATPAK:
            self._run_in_pty(["flatpak", "update", "-y", pkg.identifier])

    def _uninstall_selected(self) -> None:
        pkg = self._selected_pkg
        if not pkg:
            return
        report = analyze_uninstall(pkg)
        dlg = ConflictWarningDialog(report, self)
        if dlg.exec() != ConflictWarningDialog.DialogCode.Accepted:
            return

        selected_paths = dlg.selected_user_data_paths
        mode = dlg.uninstall_mode
        self._pending_user_data_cleanup = selected_paths

        if pkg.source in (PackageSource.OFFICIAL, PackageSource.AUR, PackageSource.LOCAL):
            flag = "-R" if mode == "r_only" else "-Rns"
            self._run_in_pty(privileged_cmd(["pacman", flag, pkg.name]))
        elif pkg.source == PackageSource.FLATPAK:
            cmd = ["flatpak", "uninstall", "-y"]
            if selected_paths:
                cmd.append("--delete-data")
            cmd.append(pkg.identifier)
            self._run_in_pty(cmd)
        elif pkg.source == PackageSource.SNAP:
            self._run_in_pty(privileged_cmd(["snap", "remove", pkg.name]))
        elif pkg.source == PackageSource.PIPX:
            self._run_in_pty(["pipx", "uninstall", pkg.name])
        elif pkg.source == PackageSource.APPIMAGE:
            try:
                Path(pkg.identifier).unlink(missing_ok=True)
                self.terminal_out.appendPlainText(f"Deleted {pkg.identifier}\n")
                for folder in self._pending_user_data_cleanup:
                    shutil.rmtree(folder, ignore_errors=True)
                    self.terminal_out.appendPlainText(f"[Deleted user data] {folder}\n")
                self._pending_user_data_cleanup = []
                self._reload_inventory()
            except OSError as exc:
                self._pending_user_data_cleanup = []
                QMessageBox.critical(self, "Delete Failed", str(exc))

    def _install_package_by_name(self, name: str) -> None:
        clean_name = name.strip()
        if not is_valid_pkg_name(clean_name):
            QMessageBox.warning(
                self, "Invalid Package Name", f"Rejected invalid package name: '{clean_name}'"
            )
            return
        pending_off = len(self._update_summary.official) if self._update_summary else 0
        report = analyze_install(clean_name, pending_off, self.caps)
        if not self._confirm_preflight(report):
            return

        if self.caps.active_aur_helper:
            self._run_in_pty([self.caps.active_aur_helper, "-S", clean_name])
        else:
            self._run_in_pty(privileged_cmd(["pacman", "-S", clean_name]))

    def _install_package(self) -> None:
        dlg = InstallPackageDialog(self.caps, self.model._icon_resolver, self)
        if dlg.exec() != InstallPackageDialog.DialogCode.Accepted or not dlg.package_name:
            return
        if dlg.selected_flatpak_id:
            self._run_in_pty(["flatpak", "install", "-y", dlg.selected_flatpak_id])
            return
        self._install_package_by_name(dlg.package_name)

    def _open_maintenance(self) -> None:
        dlg = MaintenanceDialog(self.caps, self)
        dlg.run_command_requested.connect(self._run_in_pty)
        dlg.exec()

    def closeEvent(self, event) -> None:
        if self._pty_thread and self._pty_thread.isRunning():
            self._pty_thread.terminate_process()
            detach_qthread(self._pty_thread, wait_ms=2000)
        for worker in (self._inv_worker, self._upd_worker, self._user_data_worker):
            detach_qthread(worker, wait_ms=1000)
        super().closeEvent(event)
