"""Main PySide6 window: channel tree, options, log and pipeline callbacks."""

from __future__ import annotations

import threading
import time
import warnings
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core import api as pu_api
from core import login as pu_login
from core import secret_store
from core import session as pu_session
from core import settings as pu_settings
from core import twig
from core.credentials import CredentialsError, load_credentials, redact_token
from core.models import (
    Channel,
    PipelineOptions,
    Project,
    Selection,
    Site,
    default_auth_file,
)
from core.pipeline import STAGE_DONE, STAGE_FETCHING, STAGE_PARSING, STAGE_WRITING
from core.reporter import ERRORS_FILENAME
from core.settings import resolve_path, section

from .cache_dialog import CacheManagerDialog
from .login import LoginDialog, LoginWorker
from .preferences import UiState, load_ui_state, save_ui_state
from .theme import (
    APP_SUBTITLE,
    APP_TITLE,
    APP_VERSION,
    _app_icon,
    _format_elapsed,
    _information,
    _information_with_actions,
    _load_stylesheet,
    _open_local_folder,
    _plural,
    _progress_count,
    _question,
    _set_style_property,
    _set_tracking,
    _warning,
    _warning_with_actions,
)
from .widgets import (
    LOG_LEVEL_COLORS,
    LOG_TIMESTAMP_COLOR,
    _ElidedLabel,
    _LogHighlighter,
    _MainHeaderBand,
    _make_card,
    _make_flat_button,
    _make_secondary_button,
)
from .worker import PipelineWorker


class _FetchCancelled(Exception):
    """Raised inside the background channel fetch when the user cancels."""


MAX_FAILED_CHANNELS_IN_DIALOG = 10
MAX_FAILED_ERROR_CHARS = 160
DEFAULT_TREE_HINT = (
    "Check a project, site, or channel to include it in the run."
)
SELECTION_COUNT_TIP = (
    "Channels checked for the next run (respects ACTIVE ONLY)."
)


def _lamp_icon_path(active: bool) -> Path:
    """Small status dot icon for the ACTIVE ONLY scope switch."""
    name = "lamp_on.svg" if active else "lamp_off.svg"
    return Path(__file__).resolve().parent / "icons" / name


def _format_failed_channels(
    failed_results: list,
    *,
    limit: int = MAX_FAILED_CHANNELS_IN_DIALOG,
    max_error_chars: int = MAX_FAILED_ERROR_CHARS,
) -> str:
    """Bullet list of failed channels for result dialogs (capped)."""
    lines: list[str] = []
    for result in failed_results[:limit]:
        sel = result.selection
        label = sel.channel_name or sel.channel_id
        error = " ".join(str(result.error or "").split())
        if len(error) > max_error_chars:
            error = error[: max_error_chars - 1].rstrip() + "…"
        if error:
            lines.append(f"  - {label} ({sel.channel_id}): {error}")
        else:
            lines.append(f"  - {label} ({sel.channel_id})")
    extra = len(failed_results) - limit
    if extra > 0:
        lines.append(f"  … (+{extra} more; see {ERRORS_FILENAME})")
    return "\n".join(lines)


class _ApiWorker(QThread):
    loaded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, fn, *args, parent=None):
        super().__init__(parent)
        self._fn = fn
        self._args = args

    def run(self) -> None:  # noqa: D401
        try:
            result = self._fn(*self._args)
        except _FetchCancelled:
            self.cancelled.emit()
            return
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact_token(f"{type(exc).__name__}: {exc}"))
            return
        self.loaded.emit(result)


class AttrMapGetterWindow(QMainWindow):
    def __init__(self, opts: PipelineOptions | None = None) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(_app_icon())
        self.setObjectName("mainWindow")
        self.resize(1280, 800)
        self.setMinimumSize(960, 640)

        self._client: pu_api.PuApiClient | None = None
        self._credentials: dict | None = None
        self._base_url: str = ""
        self._dataflow_base_url: str = ""

        self._project_cache: dict[str, Project] = {}
        self._site_cache: dict[str, Site] = {}
        self._channel_cache: dict[str, Channel] = {}

        self._checked_channels: set[str] = set()
        self._site_intent: set[str] = set()
        self._project_intent: set[str] = set()

        # Tree empty-state bookkeeping.
        self._bootstrap_attempted: bool = False
        self._projects_state: str = "idle"
        self._projects_error: str = ""
        self._search_no_match: bool = False
        self._run_started_at: float | None = None

        self._suppress_changed = False
        self._suppress_expand = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._flush_search)
        self._api_workers: list[QThread] = []
        self._worker: PipelineWorker | None = None
        self._fetching_worker: bool = False
        self._fetch_worker: _ApiWorker | None = None
        self._fetch_cancel_event: threading.Event | None = None
        self._cancel_requested: bool = False
        # Directory the running worker actually writes to. Captured at
        # Start time so callbacks read the same value even if the user
        # edits the Options card mid-run.
        self._active_reports_dir: Path | None = None
        # Layout choice of the running worker (True = project/site folders).
        self._active_group_by_site: bool | None = None
        # Options snapshot of the running worker (used by "Retry failed").
        self._active_run_options: PipelineOptions | None = None
        # (failed selections, options) waiting for the old worker to finish.
        self._pending_retry: tuple[list[Selection], PipelineOptions] | None = None
        # Login state and worker.
        self._session_ok: bool = False
        # Set when a request/warning shows the server session really failed
        # (401/403, login redirect); reset for each pipeline run.
        self._auth_failure_seen: bool = False
        self._last_login_email: str = ""
        self._login_worker: LoginWorker | None = None
        self._login_dialog: LoginDialog | None = None

        self._build_ui()
        self._restore_ui_state()
        self._apply_initial_options(opts)

        QTimer.singleShot(0, self._bootstrap)

    def _restore_ui_state(self) -> None:
        """Restore the last used Options card values and window layout."""
        state = load_ui_state()
        if state.out_dir:
            self._out_edit.setText(state.out_dir)
            self._out_edit.setCursorPosition(0)
        self._refresh_check.setChecked(bool(state.refresh))
        if state.group_by_site is not None:
            self._group_site_check.setChecked(bool(state.group_by_site))
        self._active_only_button.setChecked(bool(state.active_only))
        self._site_mapping_check.setChecked(
            bool(state.site_rule_mapping_only)
        )
        self._rulebox_attrs_edit.setText(state.rulebox_attrs)
        index = self._rulebox_attr_match_combo.findData(
            state.rulebox_attr_match
        )
        if index >= 0:
            self._rulebox_attr_match_combo.setCurrentIndex(index)
        master = bool(state.rulebox_enabled)
        intermediate = master and bool(state.rulebox_intermediate)
        self._rulebox_check.blockSignals(True)
        self._rulebox_inter_check.blockSignals(True)
        try:
            self._rulebox_check.setChecked(master)
            self._rulebox_inter_check.setChecked(intermediate)
        finally:
            self._rulebox_check.blockSignals(False)
            self._rulebox_inter_check.blockSignals(False)
        self._on_rulebox_toggled(master)
        if not state.geometry.isEmpty():
            self.restoreGeometry(state.geometry)
        if not state.splitter_state.isEmpty():
            self._splitter.restoreState(state.splitter_state)

    def _save_ui_state(self) -> None:
        """Persist Options card values and window layout for next launch."""
        state = UiState(
            out_dir=self._out_edit.text().strip(),
            refresh=self._refresh_check.isChecked(),
            group_by_site=self._group_site_check.isChecked(),
            rulebox_enabled=self._rulebox_check.isChecked(),
            rulebox_intermediate=self._rulebox_inter_check.isChecked(),
            rulebox_attrs=self._rulebox_attrs_edit.text(),
            rulebox_attr_match=str(
                self._rulebox_attr_match_combo.currentData() or "exact"
            ),
            site_rule_mapping_only=self._site_mapping_check.isChecked(),
            active_only=self._active_only_button.isChecked(),
            geometry=self.saveGeometry(),
            splitter_state=self._splitter.saveState(),
        )
        try:
            save_ui_state(state)
        except Exception as exc:  # noqa: BLE001 - saving is best-effort
            self._log("WARNING", f"Could not save UI state: {exc}")

    def _apply_initial_options(self, opts: PipelineOptions | None) -> None:
        """Overlay non-default CLI options on the restored Options card.

        ``python main.py`` passes a default ``PipelineOptions``; values
        equal to the defaults leave the remembered GUI state untouched.
        Explicit CLI flags (e.g. ``--out``, ``--refresh``, ``--rulebox``)
        override the remembered values for this launch.
        """
        if opts is None:
            return
        defaults = PipelineOptions()
        if opts.refresh != defaults.refresh:
            self._refresh_check.setChecked(bool(opts.refresh))
        if opts.group_by_site != defaults.group_by_site:
            self._group_site_check.setChecked(bool(opts.group_by_site))
        if opts.active_only != defaults.active_only:
            self._active_only_button.setChecked(bool(opts.active_only))
        if opts.site_rule_mapping_only != defaults.site_rule_mapping_only:
            self._site_mapping_check.setChecked(
                bool(opts.site_rule_mapping_only)
            )
        if Path(opts.out_dir) != Path(defaults.out_dir):
            self._out_edit.setText(str(opts.out_dir))
            self._out_edit.setCursorPosition(0)
        if tuple(opts.rulebox_attrs or ()) != tuple(
            defaults.rulebox_attrs or ()
        ):
            self._rulebox_attrs_edit.setText(", ".join(opts.rulebox_attrs or ()))
        if opts.rulebox_attr_match != defaults.rulebox_attr_match:
            match = "broad" if opts.rulebox_attr_match == "broad" else "exact"
            self._rulebox_attr_match_combo.setCurrentIndex(
                self._rulebox_attr_match_combo.findData(match)
            )

        stages = tuple(opts.rulebox_stages or ())
        if stages != tuple(defaults.rulebox_stages or ()):
            master = bool(stages)
            intermediate = master and "intermediate" in stages
            # Block signals while setting initial state so the intermediate
            # confirmation dialog is not shown at startup; sync enabled
            # state explicitly afterwards.
            self._rulebox_check.blockSignals(True)
            self._rulebox_inter_check.blockSignals(True)
            try:
                self._rulebox_check.setChecked(master)
                self._rulebox_inter_check.setChecked(intermediate)
            finally:
                self._rulebox_check.blockSignals(False)
                self._rulebox_inter_check.blockSignals(False)
            self._on_rulebox_toggled(master)

    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("centralWidget")
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_header())

        body = QWidget()
        body.setObjectName("mainBody")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(18, 16, 18, 16)
        body_layout.setSpacing(12)
        body_layout.addWidget(self._build_splitter(), 1)
        body_layout.addWidget(self._build_status_bar())
        root.addWidget(body, 1)

        self._build_shortcuts()
        self._refresh_start_enabled()

    def _build_shortcuts(self) -> None:
        """Window-wide shortcuts: search, start, cancel and sign in."""
        self._shortcuts: list[QShortcut] = []

        def add(sequence: str, handler) -> QShortcut:
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(handler)
            self._shortcuts.append(shortcut)
            return shortcut

        self._shortcut_focus_search = add("Ctrl+F", self._focus_search)
        self._shortcut_start = add("Ctrl+Return", self._shortcut_start_pipeline)
        self._shortcut_start_enter = add(
            "Ctrl+Enter", self._shortcut_start_pipeline
        )
        self._shortcut_cancel = add("Esc", self._shortcut_cancel_pipeline)
        self._shortcut_login = add("Ctrl+L", self._on_login_clicked)

    def _focus_search(self) -> None:
        self._search_edit.setFocus()
        self._search_edit.selectAll()

    def _shortcut_start_pipeline(self) -> None:
        if self._start_button.isEnabled():
            self._on_start_clicked()

    def _shortcut_cancel_pipeline(self) -> None:
        if self._cancel_button.isEnabled():
            self._on_cancel_clicked()

    def _build_header(self) -> QWidget:
        frame = _MainHeaderBand()
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(24, 12, 18, 18)
        layout.setSpacing(12)

        mark = QLabel(frame)
        mark.setObjectName("headerMark")
        mark.setAttribute(Qt.WA_TranslucentBackground, True)
        mark.setFixedSize(38, 38)
        pixmap = _app_icon().pixmap(38, 38)
        if not pixmap.isNull():
            mark.setPixmap(pixmap)
        layout.addWidget(mark, 0, Qt.AlignVCenter)

        kicker = _ElidedLabel("PRODUCTSUP DATAFLOW", frame)
        kicker.setObjectName("headerKicker")
        _set_tracking(kicker, 1.8)
        title = _ElidedLabel(APP_TITLE, frame)
        title.setObjectName("titleLabel")
        subtitle = _ElidedLabel(APP_SUBTITLE, frame)
        subtitle.setObjectName("subtitleLabel")
        version = QLabel(APP_VERSION, frame)
        version.setObjectName("versionLabel")

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(0)
        text_box.addWidget(kicker)
        text_box.addWidget(title)
        text_box.addWidget(subtitle)

        self._session_badge = QLabel("○ Not signed in", frame)
        self._session_badge.setObjectName("sessionBadge")
        self._session_badge.setProperty("signedIn", False)
        self._session_badge.setAlignment(Qt.AlignCenter)

        self._start_button = QPushButton("Start")
        self._start_button.setProperty("primary", True)
        self._start_button.clicked.connect(self._on_start_clicked)

        self._login_button = QPushButton("Sign in")
        self._login_button.setProperty("secondary", True)
        self._login_button.clicked.connect(self._on_login_clicked)

        self._start_reason = QLabel("", frame)
        self._start_reason.setObjectName("startReason")
        self._start_reason.setVisible(False)

        self._cancel_button = _make_secondary_button("Cancel")
        self._cancel_button.setEnabled(False)
        self._cancel_button.clicked.connect(self._on_cancel_clicked)

        layout.addLayout(text_box)
        layout.addStretch(1)
        layout.addWidget(version, 0, Qt.AlignVCenter)
        layout.addSpacing(6)
        layout.addWidget(self._session_badge, 0, Qt.AlignVCenter)
        layout.addWidget(self._login_button, 0, Qt.AlignVCenter)
        layout.addWidget(self._start_reason, 0, Qt.AlignVCenter)
        layout.addWidget(self._start_button, 0, Qt.AlignVCenter)
        layout.addWidget(self._cancel_button, 0, Qt.AlignVCenter)
        return frame

    def _build_splitter(self) -> QWidget:
        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("mainSplitter")
        splitter.setHandleWidth(12)
        splitter.addWidget(self._build_tree_card())
        splitter.addWidget(self._build_right_column())
        splitter.setStretchFactor(0, 55)
        splitter.setStretchFactor(1, 45)
        splitter.setSizes([700, 580])
        self._splitter = splitter
        return splitter

    def _build_tree_card(self) -> QWidget:
        card, layout = _make_card(
            "Channels", icon_name="tree", eyebrow="01 / SOURCES"
        )

        search_row = QHBoxLayout()
        search_row.setContentsMargins(20, 4, 20, 8)
        self._search_edit = QLineEdit()
        self._search_edit.setObjectName("searchInput")
        self._search_edit.setPlaceholderText(
            "Filter loaded nodes (name or ID)…"
        )
        self._search_edit.setAccessibleName("Filter channels")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setToolTip(
            "Filters only the nodes already loaded in the tree. Expand a "
            "project or site first to load its children; unloaded sites and "
            "their channels are not searched."
        )
        self._search_edit.textChanged.connect(self._on_search_input)
        search_row.addWidget(self._search_edit, 1)
        layout.addLayout(search_row)

        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(20, 0, 20, 12)
        filter_row.setSpacing(8)
        self._active_only_button = QPushButton("ACTIVE ONLY")
        self._active_only_button.setObjectName("scopeSwitch")
        self._active_only_button.setCheckable(True)
        self._active_only_button.setIconSize(QSize(8, 8))
        self._active_only_button.setIcon(QIcon(str(_lamp_icon_path(False))))
        self._active_only_button.setAccessibleName("Show active channels only")
        self._active_only_button.setToolTip(
            "Show active channels only. Inactive channels are hidden and "
            "excluded from the next run; turn this off to bring them back."
        )
        _set_tracking(self._active_only_button, 1.1)
        self._active_only_button.toggled.connect(self._on_active_only_toggled)

        self._active_only_count = QLabel("")
        self._active_only_count.setObjectName("scopeCount")
        self._active_only_count.setVisible(False)
        self._active_only_count.setToolTip(
            "Inactive channels hidden by ACTIVE ONLY and excluded from the "
            "next run."
        )

        expand_btn = _make_flat_button("Expand all")
        collapse_btn = _make_flat_button("Collapse all")
        expand_btn.clicked.connect(lambda: self._tree.expandAll())
        collapse_btn.clicked.connect(lambda: self._tree.collapseAll())

        filter_row.addWidget(self._active_only_button, 0, Qt.AlignVCenter)
        filter_row.addWidget(self._active_only_count, 0, Qt.AlignVCenter)
        filter_row.addStretch(1)
        filter_row.addWidget(expand_btn)
        filter_row.addWidget(collapse_btn)
        layout.addLayout(filter_row)

        self._tree_stack = QStackedWidget()
        self._tree_stack.setObjectName("treeStack")

        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.setUniformRowHeights(True)
        self._tree.setIndentation(16)
        self._tree.itemExpanded.connect(self._on_item_expanded)
        self._tree.itemChanged.connect(self._on_item_changed)
        self._tree_stack.addWidget(self._tree)

        self._tree_empty_page = QWidget()
        self._tree_empty_page.setObjectName("treeEmptyState")
        empty_layout = QVBoxLayout(self._tree_empty_page)
        empty_layout.setContentsMargins(32, 24, 32, 24)
        empty_layout.setSpacing(8)
        empty_layout.addStretch(1)

        self._tree_empty_title = QLabel("Not signed in")
        self._tree_empty_title.setObjectName("treeEmptyTitle")
        self._tree_empty_title.setAlignment(Qt.AlignCenter)
        self._tree_empty_title.setWordWrap(True)
        self._tree_empty_title.setFixedWidth(360)
        self._tree_empty_text = QLabel("")
        self._tree_empty_text.setObjectName("treeEmptyText")
        self._tree_empty_text.setAlignment(Qt.AlignCenter)
        self._tree_empty_text.setWordWrap(True)
        self._tree_empty_text.setFixedWidth(360)
        empty_layout.addWidget(self._tree_empty_title)
        empty_layout.addWidget(self._tree_empty_text)
        empty_layout.addStretch(1)
        self._tree_stack.addWidget(self._tree_empty_page)

        self._tree_hint = QLabel(DEFAULT_TREE_HINT)
        self._tree_hint.setObjectName("hintLabel")
        self._tree_hint.setWordWrap(True)

        self._selection_count = QLabel("0 selected")
        self._selection_count.setObjectName("selectionCount")
        self._selection_count.setProperty("active", False)
        self._selection_count.setAlignment(Qt.AlignCenter)
        self._selection_count.setToolTip(SELECTION_COUNT_TIP)

        footer = QHBoxLayout()
        footer.setContentsMargins(20, 0, 20, 16)
        footer.setSpacing(12)
        footer.addWidget(self._tree_hint, 1)
        footer.addWidget(
            self._selection_count, 0, Qt.AlignRight | Qt.AlignTop
        )

        layout.addWidget(self._tree_stack, 1)
        layout.addLayout(footer)
        self._update_tree_page()
        return card

    def _build_right_column(self) -> QWidget:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self._build_options_card())
        layout.addWidget(self._build_log_card(), 1)
        return wrapper

    @staticmethod
    def _make_option_group(title: str) -> tuple[QWidget, QVBoxLayout]:
        """Titled section inside the Options card."""
        group = QWidget()
        group.setObjectName("optionGroup")
        group_layout = QVBoxLayout(group)
        group_layout.setContentsMargins(0, 0, 0, 0)
        group_layout.setSpacing(8)
        label = QLabel(title)
        label.setObjectName("optionGroupLabel")
        _set_tracking(label, 1.2)
        group_layout.addWidget(label)
        return group, group_layout

    def _build_options_card(self) -> QWidget:
        card, layout = _make_card(
            "Options", icon_name="sliders", eyebrow="02 / SETTINGS"
        )

        scroll = QScrollArea()
        scroll.setObjectName("optionsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.viewport().setObjectName("optionsViewport")
        form_host = QWidget()
        form_host.setObjectName("optionsForm")
        form_layout = QVBoxLayout(form_host)
        form_layout.setContentsMargins(20, 6, 20, 12)
        form_layout.setSpacing(10)

        self._refresh_check = QCheckBox(
            "Refresh all caches (HTML + Twig + rulebox)"
        )
        self._refresh_check.setChecked(False)
        self._refresh_check.setToolTip(
            "When checked, cached overview HTML is re-fetched and the Twig "
            "(intermediate + export) and rulebox (intermediate + export + "
            "cached empty results + list names) caches are ignored and "
            "rebuilt. Leave unchecked to reuse all caches."
        )

        self._group_site_check = QCheckBox(
            "Split reports into site subfolders (reports/project/site)"
        )
        self._group_site_check.setChecked(
            bool(section("report").get("group_by_site", True))
        )
        self._group_site_check.setToolTip(
            "When checked, per-channel reports are written to "
            "reports/{project}/{site}/; unchecked puts them directly in "
            "reports/{project}/."
        )

        self._rulebox_check = QCheckBox(
            "Include export-stage ruleboxes (adds Ruleboxes sheet)"
        )
        self._rulebox_check.setChecked(False)
        self._rulebox_check.setToolTip(
            "When off, export-stage focus pages for ruleboxes are skipped "
            "and the Ruleboxes sheet is omitted. Export-stage fetching is "
            "quick; enable intermediate-stage ruleboxes below only when "
            "needed."
        )
        self._rulebox_inter_check = QCheckBox(
            "Include intermediate-stage ruleboxes (slower)"
        )
        self._rulebox_inter_check.setChecked(False)
        self._rulebox_inter_check.setEnabled(False)
        self._rulebox_inter_check.setToolTip(
            "Fetch intermediate-stage ruleboxes in addition to the export "
            "stage. Requires export-stage ruleboxes above and may "
            "significantly increase processing time."
        )
        self._site_mapping_check = QCheckBox("Site Rule Mapping Only")
        self._site_mapping_check.setChecked(False)
        self._site_mapping_check.setToolTip(
            "Write one site-level 7-column report per site "
            "(feed name, link, Export attribute, rules, Intermediate "
            "attribute, rules, Import attribute) with one row per main "
            "connection chain (Export -> Intermediate -> Import). "
            "Per-channel reports and summary sheets are not written in "
            "this mode."
        )

        rulebox_attrs_row = QHBoxLayout()
        rulebox_attrs_row.setContentsMargins(0, 0, 0, 0)
        rulebox_attrs_row.setSpacing(8)
        self._rulebox_attrs_label = QLabel("RULEBOX ATTRS")
        self._rulebox_attrs_label.setObjectName("sectionLabel")
        _set_tracking(self._rulebox_attrs_label, 1.1)
        self._rulebox_attrs_label.setEnabled(False)
        self._rulebox_attrs_edit = QLineEdit()
        self._rulebox_attrs_edit.setObjectName("searchInput")
        self._rulebox_attrs_edit.setPlaceholderText(
            "optional, comma-separated; empty = all attrs with ruleboxes"
        )
        self._rulebox_attrs_edit.setEnabled(False)
        self._rulebox_attr_match_combo = QComboBox()
        self._rulebox_attr_match_combo.addItem("Exact", "exact")
        self._rulebox_attr_match_combo.addItem("Broad (contains)", "broad")
        self._rulebox_attr_match_combo.setToolTip(
            "How Rulebox attrs are matched: Exact compares full attribute "
            "names (case-insensitive); Broad matches any substring."
        )
        self._rulebox_attr_match_combo.setEnabled(False)
        self._rulebox_check.toggled.connect(self._on_rulebox_toggled)
        self._rulebox_inter_check.toggled.connect(
            self._on_rulebox_intermediate_toggled
        )
        rulebox_attrs_row.addWidget(self._rulebox_attrs_label)
        rulebox_attrs_row.addWidget(self._rulebox_attrs_edit, 1)
        rulebox_attrs_row.addWidget(self._rulebox_attr_match_combo)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_label = QLabel("OUTPUT DIR")
        out_label.setObjectName("sectionLabel")
        _set_tracking(out_label, 1.1)
        # Size row labels to the widest actual text so nothing clips at
        # narrower window widths.
        for label in (self._rulebox_attrs_label, out_label):
            label.ensurePolished()
        label_width = (
            max(
                self._rulebox_attrs_label.sizeHint().width(),
                out_label.sizeHint().width(),
            )
            + 12
        )
        self._rulebox_attrs_label.setMinimumWidth(label_width)
        out_label.setMinimumWidth(label_width)
        self._out_edit = QLineEdit(str(resolve_path(section("paths")["out_dir"])))
        self._out_edit.setObjectName("searchInput")
        # Show the start of long paths instead of scrolling to the tail.
        self._out_edit.setCursorPosition(0)
        browse_btn = _make_secondary_button("Browse…")
        browse_btn.clicked.connect(self._on_browse_out_dir)
        out_row.addWidget(out_label)
        out_row.addWidget(self._out_edit, 1)
        out_row.addWidget(browse_btn)

        run_group, run_layout = self._make_option_group("RUN")
        run_layout.addWidget(self._refresh_check)
        run_layout.addWidget(self._group_site_check)
        run_layout.addWidget(self._site_mapping_check)

        rulebox_group, rulebox_layout = self._make_option_group("RULEBOX")
        rulebox_layout.addWidget(self._rulebox_check)
        rulebox_layout.addWidget(self._rulebox_inter_check)
        rulebox_layout.addLayout(rulebox_attrs_row)

        output_group, output_layout = self._make_option_group("OUTPUT")
        output_layout.addLayout(out_row)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)
        self._reload_config_button = _make_secondary_button("Reload config")
        self._reload_config_button.setToolTip(
            "Re-read config/settings.json without restarting. Changes apply "
            "to the GUI defaults and to the next run."
        )
        self._reload_config_button.clicked.connect(
            self._on_reload_config_clicked
        )
        self._cache_button = _make_secondary_button("Caches…")
        self._cache_button.setToolTip(
            "Inspect and clear cached HTML, Twig and rulebox data in the "
            "output folder."
        )
        self._cache_button.clicked.connect(
            self._on_open_cache_manager_clicked
        )
        # Leave a little horizontal slack so labels never clip under
        # larger font metrics.
        for button in (self._reload_config_button, self._cache_button):
            button.setMinimumWidth(button.sizeHint().width() + 12)
        actions_row.addWidget(self._reload_config_button)
        actions_row.addWidget(self._cache_button)
        actions_row.addStretch(1)

        form_layout.addWidget(run_group)
        form_layout.addWidget(rulebox_group)
        form_layout.addWidget(output_group)
        form_layout.addLayout(actions_row)
        form_layout.addStretch(1)

        scroll.setWidget(form_host)
        layout.addWidget(scroll, 1)
        return card

    def _build_log_card(self) -> QWidget:
        copy_btn = _make_flat_button("Copy")
        copy_btn.setObjectName("logCopyButton")
        copy_btn.setToolTip("Copy the whole log to the clipboard.")
        copy_btn.clicked.connect(self._on_copy_log_clicked)
        clear_btn = _make_flat_button("Clear")
        clear_btn.setObjectName("logClearButton")
        clear_btn.setToolTip("Clear the activity log.")
        clear_btn.clicked.connect(self._on_clear_log_clicked)
        self._log_copy_button = copy_btn
        self._log_clear_button = clear_btn

        card, layout = _make_card(
            "Log",
            icon_name="terminal",
            eyebrow="03 / ACTIVITY",
            header_widgets=(copy_btn, clear_btn),
        )

        content_layout = QVBoxLayout()
        content_layout.setContentsMargins(20, 4, 20, 18)

        self._log_view = QPlainTextEdit()
        self._log_view.setObjectName("logTextEdit")
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(5000)
        self._log_view.setPlaceholderText(
            "No activity yet. Pipeline events and errors appear here."
        )
        self._log_highlighter = _LogHighlighter(self._log_view.document())
        self._log_view.textChanged.connect(self._update_log_actions)
        self._log_copy_button.setEnabled(False)
        self._log_clear_button.setEnabled(False)

        content_layout.addWidget(self._log_view)
        layout.addLayout(content_layout)
        return card

    def _build_status_bar(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("statusBarFrame")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(20, 10, 20, 10)
        layout.setSpacing(12)

        self._progress_bar = QProgressBar()
        self._progress_bar.setObjectName("progressBar")
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setFixedHeight(8)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setVisible(False)

        self._progress_label = QLabel("")
        self._progress_label.setObjectName("progressLabel")
        self._progress_label.setVisible(False)

        self._status_value = QLabel("Idle")
        self._status_value.setObjectName("statusValue")
        self._status_value.setProperty("status", "ready")

        layout.addWidget(self._progress_bar, 10)
        layout.addWidget(self._progress_label)
        layout.addStretch(1)
        layout.addWidget(self._status_value)
        return frame

    def _set_projects_state(self, state: str, error: str = "") -> None:
        """Update project-load status and error together, then re-render."""
        self._projects_state = state
        self._projects_error = error
        if hasattr(self, "_tree_stack"):
            self._update_tree_page()

    def _bootstrap(self) -> None:
        self._bootstrap_attempted = True
        try:
            self._credentials = load_credentials()
        except CredentialsError as exc:
            self._log("ERROR", str(exc))
            self._set_status_value("No credentials", "error")
            self._set_projects_state(
                "error", "config/credentials.json is missing or invalid."
            )
            self._refresh_login_button()
            self._refresh_start_enabled()
            _warning(
                self,
                "Cannot start",
                "config/credentials.json is missing or invalid.\n\n" f"{exc}",
            )
            return

        self._base_url = self._credentials["base_url"]
        self._dataflow_base_url = self._credentials["dataflow_base_url"]

        try:
            self._client = pu_api.PuApiClient(
                self._credentials["token"], self._base_url
            )
        except ValueError as exc:
            self._log("ERROR", f"API client init failed: {exc}")
            self._set_status_value("Init failed", "error")
            self._set_projects_state(
                "error", f"API client init failed: {exc}"
            )
            self._refresh_login_button()
            self._refresh_start_enabled()
            return

        self._log("INFO", f"API base URL:      {self._base_url}")
        self._log("INFO", f"Dataflow base URL: {self._dataflow_base_url}")

        self._session_ok = pu_session.session_exists()
        if self._session_ok:
            self._log("INFO", "pu_auth.json found.")
        else:
            self._log(
                "WARNING",
                "pu_auth.json not found. Click [Sign in] to authenticate.",
            )
            self._set_status_value("Not signed in", "error")

        self._refresh_login_button()
        self._refresh_start_enabled()
        self._load_projects()

    def _load_projects(self) -> None:
        if self._client is None:
            return
        self._set_projects_state("loading")
        self._log("INFO", "Loading projects…")
        self._set_status_value("Loading projects", "running")

        worker = _ApiWorker(self._client.list_projects, parent=self)
        worker.loaded.connect(self._on_projects_loaded)
        worker.failed.connect(self._on_api_failed)
        worker.finished.connect(lambda w=worker: self._release_worker(w))
        self._api_workers.append(worker)
        worker.start()

    def _on_projects_loaded(self, projects: list[Project]) -> None:
        self._log("INFO", f"Loaded {len(projects)} project(s).")
        self._tree.clear()
        self._search_no_match = False

        self._suppress_changed = True
        try:
            for proj in projects:
                self._project_cache[proj.id] = proj
                item = QTreeWidgetItem(self._tree)
                item.setText(0, proj.name or proj.id)
                item.setData(
                    0,
                    Qt.UserRole,
                    {
                        "type": "project",
                        "id": proj.id,
                        "loaded": False,
                        "loading": False,
                        "data": proj,
                    },
                )
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(0, Qt.Unchecked)
                item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
        finally:
            self._suppress_changed = False

        self._set_projects_state("loaded")
        self._set_status_value("Ready", "ready")
        self._on_search_changed(self._search_edit.text())
        self._update_active_only_count()
        self._refresh_start_enabled()

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        if self._suppress_expand:
            return
        info = item.data(0, Qt.UserRole) or {}
        node_type = info.get("type")
        if info.get("loaded") or info.get("loading"):
            return

        if node_type == "project":
            info["loading"] = True
            item.setData(0, Qt.UserRole, info)
            self._load_sites(item, info["data"])
        elif node_type == "site":
            info["loading"] = True
            item.setData(0, Qt.UserRole, info)
            self._load_channels(item, info["data"])

    def _load_sites(self, project_item: QTreeWidgetItem, project: Project) -> None:
        if self._client is None:
            return
        self._log("INFO", f"Loading sites for '{project.name}' …")
        worker = _ApiWorker(self._client.list_sites, project.id, parent=self)
        worker.loaded.connect(
            lambda sites, item=project_item, proj=project: (
                self._populate_sites(item, proj, sites)
            )
        )
        worker.failed.connect(
            lambda err, item=project_item: self._on_child_load_failed(item, err)
        )
        worker.finished.connect(lambda w=worker: self._release_worker(w))
        self._api_workers.append(worker)
        worker.start()

    def _populate_sites(
        self,
        project_item: QTreeWidgetItem,
        project: Project,
        sites: list[Site],
    ) -> None:
        info = project_item.data(0, Qt.UserRole) or {}
        info["loading"] = False
        info["loaded"] = True
        project_item.setData(0, Qt.UserRole, info)
        project_item.takeChildren()

        project_intent = project.id in self._project_intent

        self._suppress_changed = True
        try:
            for site in sites:
                self._site_cache[site.id] = site
                item = QTreeWidgetItem(project_item)
                item.setText(0, site.title or site.id)
                item.setData(
                    0,
                    Qt.UserRole,
                    {
                        "type": "site",
                        "id": site.id,
                        "loaded": False,
                        "loading": False,
                        "data": site,
                    },
                )
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
                if project_intent or site.id in self._site_intent:
                    item.setCheckState(0, Qt.Checked)
                else:
                    item.setCheckState(0, Qt.Unchecked)
            self._update_parent_check_state(project_item)
        finally:
            self._suppress_changed = False

        self._on_search_changed(self._search_edit.text())
        self._refresh_start_enabled()

    def _load_channels(self, site_item: QTreeWidgetItem, site: Site) -> None:
        if self._client is None:
            return
        project = self._project_cache.get(site.project_id)
        if project is None:
            self._log("ERROR", f"Unknown project for site {site.id}, skipping.")
            return

        self._log("INFO", f"Loading channels for '{site.title}' …")
        worker = _ApiWorker(self._client.list_channels, site, project, parent=self)
        worker.loaded.connect(
            lambda channels, item=site_item, s=site: (
                self._populate_channels(item, s, channels)
            )
        )
        worker.failed.connect(
            lambda err, item=site_item: self._on_child_load_failed(item, err)
        )
        worker.finished.connect(lambda w=worker: self._release_worker(w))
        self._api_workers.append(worker)
        worker.start()

    def _populate_channels(
        self,
        site_item: QTreeWidgetItem,
        site: Site,
        channels: list[Channel],
    ) -> None:
        info = site_item.data(0, Qt.UserRole) or {}
        info["loading"] = False
        info["loaded"] = True
        site_item.setData(0, Qt.UserRole, info)
        site_item.takeChildren()

        project_intent = site.project_id in self._project_intent
        site_intent = site.id in self._site_intent

        self._suppress_changed = True
        try:
            for ch in channels:
                self._channel_cache[ch.id] = ch
                item = QTreeWidgetItem(site_item)
                item.setText(0, self._channel_label(ch))
                item.setData(
                    0,
                    Qt.UserRole,
                    {
                        "type": "channel",
                        "id": ch.id,
                        "data": ch,
                    },
                )
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setToolTip(
                    0,
                    f"id={ch.id}\n"
                    f"active={ch.active}\n"
                    f"format={ch.fmt}\n"
                    f"url={ch.url or '(none)'}",
                )
                if project_intent or site_intent or ch.id in self._checked_channels:
                    item.setCheckState(0, Qt.Checked)
                    self._checked_channels.add(ch.id)
                else:
                    item.setCheckState(0, Qt.Unchecked)
            self._update_parent_check_state(site_item)
        finally:
            self._suppress_changed = False

        self._on_search_changed(self._search_edit.text())
        self._update_active_only_count()
        self._refresh_start_enabled()

    @staticmethod
    def _channel_label(ch: Channel) -> str:
        tags: list[str] = []
        if not ch.active:
            tags.append("[inactive]")
        if not ch.url:
            tags.append("[no feed url]")
        prefix = " ".join(tags) + " " if tags else ""
        return f"{prefix}{ch.name or ch.id}"

    def _on_child_load_failed(self, item: QTreeWidgetItem, message: str) -> None:
        info = item.data(0, Qt.UserRole) or {}
        info["loading"] = False
        info["loaded"] = True
        item.setData(0, Qt.UserRole, info)
        item.takeChildren()

        error_item = QTreeWidgetItem(item)
        error_item.setText(0, f"Error: {message}")
        error_item.setData(0, Qt.UserRole, {"type": "error"})
        error_item.setDisabled(True)

        self._log("ERROR", f"Load failed: {message}")
        self._on_search_changed(self._search_edit.text())
        self._refresh_start_enabled()

    def _on_api_failed(self, message: str) -> None:
        self._log("ERROR", message)
        self._set_status_value("API error", "error")
        self._set_projects_state("error", message)
        _warning(self, "API error", message)

    def _release_worker(self, worker: QThread) -> None:
        try:
            self._api_workers.remove(worker)
        except ValueError:
            pass
        worker.deleteLater()

    def _on_item_changed(self, item: QTreeWidgetItem, _column: int) -> None:
        if self._suppress_changed:
            return
        info = item.data(0, Qt.UserRole) or {}
        node_type = info.get("type")
        state = item.checkState(0)

        self._suppress_changed = True
        try:
            if node_type == "project":
                self._apply_state_down(item, state)
                self._update_intent(self._project_intent, info["id"], state)
                if state == Qt.Unchecked:
                    self._clear_intent_below_project(info["id"])
            elif node_type == "site":
                self._apply_state_down(item, state)
                self._update_intent(self._site_intent, info["id"], state)
                self._update_parent_check_state(item.parent())
            elif node_type == "channel":
                if state == Qt.Checked:
                    self._checked_channels.add(info["id"])
                else:
                    self._checked_channels.discard(info["id"])
                self._update_parent_check_state(item.parent())
        finally:
            self._suppress_changed = False

        self._refresh_start_enabled()

    def _apply_state_down(self, item: QTreeWidgetItem, state: Qt.CheckState) -> None:
        for i in range(item.childCount()):
            child = item.child(i)
            child_info = child.data(0, Qt.UserRole) or {}
            child_type = child_info.get("type")
            child_id = child_info.get("id")

            if state == Qt.Checked:
                child.setCheckState(0, Qt.Checked)
                if child_type == "channel" and child_id:
                    self._checked_channels.add(child_id)
                elif child_type == "site" and child_id:
                    self._site_intent.add(child_id)
                elif child_type == "project" and child_id:
                    self._project_intent.add(child_id)
            elif state == Qt.Unchecked:
                child.setCheckState(0, Qt.Unchecked)
                if child_type == "channel" and child_id:
                    self._checked_channels.discard(child_id)
                elif child_type == "site" and child_id:
                    self._site_intent.discard(child_id)
                elif child_type == "project" and child_id:
                    self._project_intent.discard(child_id)

            self._apply_state_down(child, state)

    def _update_intent(
        self, bucket: set[str], item_id: str, state: Qt.CheckState
    ) -> None:
        if state == Qt.Checked:
            bucket.add(item_id)
        else:
            bucket.discard(item_id)

    def _clear_intent_below_project(self, project_id: str) -> None:
        stale = [
            sid
            for sid in self._site_intent
            if sid in self._site_cache
            and self._site_cache[sid].project_id == project_id
        ]
        for sid in stale:
            self._site_intent.discard(sid)

    def _update_parent_check_state(self, parent: QTreeWidgetItem | None) -> None:
        if parent is None:
            return
        states: list[Qt.CheckState] = []
        for i in range(parent.childCount()):
            child = parent.child(i)
            info = child.data(0, Qt.UserRole) or {}
            if info.get("type") in (None, "error", "placeholder"):
                continue
            states.append(child.checkState(0))

        if not states:
            return

        if all(s == Qt.Checked for s in states):
            new_state = Qt.Checked
        elif all(s == Qt.Unchecked for s in states):
            new_state = Qt.Unchecked
        else:
            new_state = Qt.PartiallyChecked

        if parent.checkState(0) != new_state:
            parent.setCheckState(0, new_state)

        info = parent.data(0, Qt.UserRole) or {}
        pid = info.get("id")
        ptype = info.get("type")
        if pid and ptype == "site":
            if new_state == Qt.Checked:
                self._site_intent.add(pid)
            else:
                self._site_intent.discard(pid)
        elif pid and ptype == "project":
            if new_state == Qt.Checked:
                self._project_intent.add(pid)
            else:
                self._project_intent.discard(pid)

        self._update_parent_check_state(parent.parent())

    def _on_search_changed(self, text: str) -> None:
        needle = (text or "").strip().lower()
        root = self._tree.invisibleRootItem()
        self._suppress_expand = True
        try:
            if not needle:
                self._set_all_visible(root)
                self._search_no_match = False
            else:
                any_visible = self._filter_tree(root, needle)
                self._search_no_match = (
                    self._tree.topLevelItemCount() > 0 and not any_visible
                )
        finally:
            self._suppress_expand = False
        self._update_tree_page()

    def _on_search_input(self, _text: str) -> None:
        self._search_timer.start()

    def _flush_search(self) -> None:
        self._on_search_changed(self._search_edit.text())

    # -- tree placeholder ----------------------------------------------

    def _not_connected(self) -> bool:
        """True when bootstrap failed before an API client was created."""
        return (
            self._projects_state == "error"
            and self._client is None
            and self._bootstrap_attempted
        )

    def _empty_tree_copy(self) -> tuple[str, str]:
        """Title and detail for the placeholder in place of the tree."""
        if self._projects_state == "error":
            detail = (
                self._projects_error
                or "Check the activity log for details, then try again."
            )
            if self._not_connected():
                return "Not connected", detail
            return "Could not load projects", detail
        if self._projects_state == "loading":
            return (
                "Loading projects…",
                "Your Productsup projects will appear here.",
            )
        if self._projects_state == "idle":
            if not self._session_ok:
                return (
                    "Not signed in",
                    "Sign in to Productsup to load projects and channels.",
                )
            return (
                "Loading projects…",
                "Your Productsup projects will appear here.",
            )
        return (
            "No projects yet",
            "This Productsup account returned no projects.",
        )

    def _update_tree_page(self) -> None:
        """Show the tree, or a placeholder for empty/no-match states."""
        needle = self._search_edit.text().strip()
        if self._tree.topLevelItemCount() == 0:
            title, detail = self._empty_tree_copy()
        elif self._search_no_match and needle:
            title = f"No loaded nodes match “{needle}”"
            if self._active_only_enabled():
                detail = (
                    "Clear the search, expand a project or site to load "
                    "more nodes, or turn off ACTIVE ONLY to see hidden "
                    "nodes."
                )
            else:
                detail = (
                    "Clear the search, or expand a project or site to "
                    "load more nodes."
                )
        else:
            self._tree_stack.setCurrentWidget(self._tree)
            return
        self._tree_empty_title.setText(title)
        self._tree_empty_text.setText(detail)
        self._tree_stack.setCurrentWidget(self._tree_empty_page)

    # -- ACTIVE ONLY scope switch --------------------------------------

    def _active_only_enabled(self) -> bool:
        button = getattr(self, "_active_only_button", None)
        return bool(button is not None and button.isChecked())

    def _is_inactive_channel_item(self, item: QTreeWidgetItem) -> bool:
        info = item.data(0, Qt.UserRole) or {}
        if info.get("type") != "channel":
            return False
        ch = self._channel_cache.get(info.get("id")) or info.get("data")
        return ch is not None and not ch.active

    def _hidden_by_active_filter(self, item: QTreeWidgetItem) -> bool:
        return self._active_only_enabled() and self._is_inactive_channel_item(
            item
        )

    def _on_active_only_toggled(self, checked: bool) -> None:
        self._active_only_button.setIcon(
            QIcon(str(_lamp_icon_path(bool(checked))))
        )
        self._on_search_changed(self._search_edit.text())
        self._update_active_only_count()
        self._refresh_start_enabled()

    def _hidden_inactive_channel_count(self) -> int:
        return sum(
            1
            for item in self._iter_channel_items()
            if self._is_inactive_channel_item(item)
        )

    def _update_active_only_count(self) -> None:
        """Keep the footer hint stable; show ACTIVE ONLY stats by the switch."""
        self._tree_hint.setText(DEFAULT_TREE_HINT)
        if not self._active_only_enabled():
            self._active_only_count.clear()
            self._active_only_count.setVisible(False)
            return
        hidden = self._hidden_inactive_channel_count()
        self._active_only_count.setText(
            f"{hidden} hidden" if hidden else "none hidden"
        )
        self._active_only_count.setVisible(True)

    def _count_skipped_inactive_checked(self) -> int:
        """Checked inactive channels excluded from the run by ACTIVE ONLY."""
        if not self._active_only_enabled():
            return 0
        skipped = 0
        for item in self._iter_channel_items():
            if item.checkState(0) != Qt.Checked:
                continue
            if self._is_inactive_channel_item(item):
                skipped += 1
        return skipped

    def _set_all_visible(self, parent: QTreeWidgetItem) -> None:
        for i in range(parent.childCount()):
            child = parent.child(i)
            child.setHidden(self._hidden_by_active_filter(child))
            self._set_all_visible(child)

    def _filter_tree(self, parent: QTreeWidgetItem, needle: str) -> bool:
        any_visible = False
        for i in range(parent.childCount()):
            child = parent.child(i)
            info = child.data(0, Qt.UserRole) or {}
            name = (child.text(0) or "").lower()
            item_id = str(info.get("id") or "").lower()
            own_match = needle in name or needle in item_id
            sub_match = self._filter_tree(child, needle)
            visible = (
                own_match or sub_match
            ) and not self._hidden_by_active_filter(child)
            child.setHidden(not visible)
            if visible and sub_match:
                child.setExpanded(True)
            if visible:
                any_visible = True
        return any_visible

    def _on_browse_out_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select output directory", self._out_edit.text() or "."
        )
        if chosen:
            self._out_edit.setText(chosen)

    # -- cache manager -------------------------------------------------

    def _current_out_dir(self) -> Path:
        raw = self._out_edit.text().strip()
        return Path(raw) if raw else resolve_path(section("paths")["out_dir"])

    def _on_open_cache_manager_clicked(self) -> None:
        dialog = CacheManagerDialog(
            self,
            self._current_out_dir(),
            is_busy=lambda: (
                self._worker is not None or self._fetching_worker
            ),
            on_cleared=self._on_caches_cleared,
        )
        dialog.exec()
        dialog.deleteLater()

    def _on_caches_cleared(self, message: str) -> None:
        self._log("INFO", message)

    # -- config reload -------------------------------------------------

    def _config_busy(self) -> bool:
        return (
            self._worker is not None
            or self._fetching_worker
            or (
                self._login_worker is not None
                and self._login_worker.isRunning()
            )
        )

    @staticmethod
    def _same_path_value(raw: str | Path, other: Path) -> bool:
        candidate = Path(raw)
        if candidate == other:
            return True
        try:
            return candidate.resolve() == other.resolve()
        except OSError:
            return False

    def _on_reload_config_clicked(self) -> None:
        if self._config_busy():
            _warning(
                self,
                "Cannot reload config",
                "A pipeline or sign-in is in progress. Wait for it to finish "
                "before reloading config/settings.json.",
            )
            return
        old_settings = pu_settings.snapshot_settings()
        old_paths = old_settings.get("paths", {})
        old_report = old_settings.get("report", {})
        old_out_default = resolve_path(old_paths.get("out_dir", "output"))
        old_group_default = bool(old_report.get("group_by_site", True))
        try:
            new_settings = pu_settings.reload_settings()
        except pu_settings.SettingsError as exc:
            self._log("ERROR", f"Config reload failed: {exc}")
            _warning(
                self,
                "Config reload failed",
                f"{pu_settings.settings_path()} was not applied; the previous "
                f"settings remain active.\n\n{exc}",
            )
            return

        changed = pu_settings.settings_diff(old_settings, new_settings)
        notes: list[str] = []
        notes.extend(
            self._apply_reloaded_config_defaults(
                new_settings, old_out_default, old_group_default
            )
        )
        notes.extend(
            self._reload_runtime_after_config(old_settings, new_settings)
        )
        if changed:
            self._log(
                "INFO",
                f"Settings reloaded ({len(changed)} change(s)): "
                + ", ".join(changed),
            )
        else:
            self._log("INFO", "Settings reloaded: no changes.")
        for note in notes:
            self._log("INFO", note)

        lines: list[str] = []
        if changed:
            lines.append(
                f"Reloaded {pu_settings.settings_path()} "
                f"({len(changed)} change(s)):"
            )
            shown = changed[:20]
            lines.extend(f"  - {key}" for key in shown)
            if len(changed) > len(shown):
                lines.append(f"  … (+{len(changed) - len(shown)} more)")
        else:
            lines.append(
                f"Reloaded {pu_settings.settings_path()}: no differences "
                "from the previous configuration."
            )
        if notes:
            lines.append("")
            lines.extend(notes)
        lines.append("")
        lines.append("Changes apply to the GUI defaults and to the next run.")
        _information(self, "Config reloaded", "\n".join(lines))

    def _apply_reloaded_config_defaults(
        self,
        new_settings: dict,
        old_out_default: Path,
        old_group_default: bool,
    ) -> list[str]:
        """Apply new defaults where the user has not customised the field."""
        notes: list[str] = []
        new_paths = new_settings.get("paths", {})
        new_report = new_settings.get("report", {})
        new_out_default = resolve_path(
            new_paths.get("out_dir", old_out_default)
        )
        current_out = self._out_edit.text().strip()
        if new_out_default != old_out_default:
            if not current_out or self._same_path_value(
                current_out, old_out_default
            ):
                self._out_edit.setText(str(new_out_default))
                self._out_edit.setCursorPosition(0)
                notes.append(
                    f"Output dir default updated to {new_out_default}."
                )
            else:
                notes.append(
                    f"Output dir kept as {current_out} "
                    f"(new default: {new_out_default})."
                )
        new_group_default = bool(
            new_report.get("group_by_site", old_group_default)
        )
        if new_group_default != old_group_default:
            if self._group_site_check.isChecked() == old_group_default:
                self._group_site_check.setChecked(new_group_default)
                notes.append(
                    "Split reports into site subfolders default updated to "
                    f"{'on' if new_group_default else 'off'}."
                )
            else:
                notes.append(
                    "Split reports into site subfolders kept at the "
                    "current choice."
                )
        return notes

    def _reload_runtime_after_config(
        self, old_settings: dict, new_settings: dict
    ) -> list[str]:
        """Re-apply stylesheet, API client and session state after reload."""
        notes: list[str] = []
        old_hosts = old_settings.get("hosts", {})
        new_hosts = new_settings.get("hosts", {})
        old_paths = old_settings.get("paths", {})
        new_paths = new_settings.get("paths", {})

        app = QApplication.instance()
        if app is not None:
            _load_stylesheet(app)

        hosts_changed = (
            old_hosts.get("api_base_url") != new_hosts.get("api_base_url")
            or old_hosts.get("dataflow_base_url")
            != new_hosts.get("dataflow_base_url")
        )
        creds_path_changed = old_paths.get(
            "credentials_file"
        ) != new_paths.get("credentials_file")
        if hosts_changed or creds_path_changed:
            try:
                creds = load_credentials()
                client = pu_api.PuApiClient(
                    creds["token"], creds["base_url"]
                )
            except (CredentialsError, ValueError) as exc:
                notes.append(
                    "API client kept (could not reload credentials): "
                    f"{exc}"
                )
                if "dataflow_base_url" in new_hosts:
                    self._dataflow_base_url = str(
                        new_hosts["dataflow_base_url"]
                    ).rstrip("/")
            else:
                old_creds = self._credentials or {}
                had_client = self._client is not None
                need_client = (
                    not had_client
                    or old_creds.get("token") != creds["token"]
                    or old_creds.get("base_url") != creds["base_url"]
                )
                self._credentials = creds
                self._base_url = creds["base_url"]
                self._dataflow_base_url = creds["dataflow_base_url"]
                if need_client:
                    self._client = client
                    notes.append(
                        "API client reloaded "
                        f"(base URL: {self._base_url})."
                    )
                    if (
                        not had_client
                        and self._tree.topLevelItemCount() == 0
                    ):
                        self._load_projects()
                        notes.append("Loading projects with the new client.")
                if (
                    old_hosts.get("dataflow_base_url")
                    != new_hosts.get("dataflow_base_url")
                ):
                    notes.append(
                        "Dataflow base URL is now "
                        f"{self._dataflow_base_url}."
                    )

        old_auth = resolve_path(
            old_paths.get("auth_file", "pu_auth.json")
        )
        new_auth = resolve_path(
            new_paths.get("auth_file", old_paths.get("auth_file", "pu_auth.json"))
        )
        if old_auth != new_auth:
            self._session_ok = pu_session.session_exists()
            notes.append(
                f"Auth file is now {new_auth}"
                + ("" if self._session_ok else " (missing; click Sign in).")
            )
            self._update_tree_page()
        self._refresh_login_button()
        self._refresh_start_enabled()
        return notes

    def _on_rulebox_toggled(self, checked: bool) -> None:
        self._rulebox_inter_check.setEnabled(checked)
        self._rulebox_attrs_label.setEnabled(checked)
        self._rulebox_attrs_edit.setEnabled(checked)
        self._rulebox_attr_match_combo.setEnabled(checked)
        if not checked:
            self._rulebox_inter_check.blockSignals(True)
            self._rulebox_inter_check.setChecked(False)
            self._rulebox_inter_check.blockSignals(False)

    def _on_rulebox_intermediate_toggled(self, checked: bool) -> None:
        if not checked:
            return
        was_master_checked = self._rulebox_check.isChecked()
        if not was_master_checked:
            self._rulebox_check.setChecked(True)
        answer = _question(
            self,
            "May increase processing time",
            "Fetching intermediate-stage ruleboxes may significantly "
            "increase processing time because additional focus pages are "
            "requested for each channel.\n\nContinue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self._rulebox_inter_check.blockSignals(True)
            self._rulebox_inter_check.setChecked(False)
            self._rulebox_inter_check.blockSignals(False)
            if not was_master_checked:
                # Restore the master toggle that was switched on only to
                # allow checking the intermediate option.
                self._rulebox_check.setChecked(False)

    def _iter_channel_items(self):
        root = self._tree.invisibleRootItem()

        def walk(item):
            for i in range(item.childCount()):
                child = item.child(i)
                info = child.data(0, Qt.UserRole) or {}
                if info.get("type") == "channel":
                    yield child
                yield from walk(child)

        yield from walk(root)

    def _collect_selections(self) -> list[Selection]:
        selections: list[Selection] = []
        active_only = self._active_only_enabled()
        for item in self._iter_channel_items():
            if item.checkState(0) != Qt.Checked:
                continue
            info = item.data(0, Qt.UserRole) or {}
            cid = info.get("id")
            ch = self._channel_cache.get(cid)
            if ch is None:
                continue
            if active_only and not ch.active:
                continue
            selections.append(ch.to_selection(self._dataflow_base_url))
        return selections

    def _refresh_start_enabled(self) -> None:
        has_creds = self._client is not None
        # Prevent clicking Start during pipeline OR during the background API fetch
        not_running = (self._worker is None) and (not self._fetching_worker)
        logged_in = self._session_ok

        selections = self._collect_selections()
        pending = self._pending_unloaded_container_count()
        # Unloaded checked containers may add channels when the run starts.
        # Loaded containers must contribute actual selections, because
        # ACTIVE ONLY may exclude every checked channel.
        has_selection = bool(selections) or pending > 0
        self._update_selection_count(len(selections), pending)

        enabled = has_creds and has_selection and not_running and logged_in
        self._start_button.setEnabled(enabled)

        if enabled:
            self._start_button.setToolTip("")
        elif self._not_connected():
            self._start_button.setToolTip(
                self._projects_error
                or "Not connected; check config/credentials.json."
            )
        elif not has_creds:
            self._start_button.setToolTip(
                "Credentials are not ready; check config/credentials.json."
            )
        elif not logged_in:
            self._start_button.setToolTip("Sign in to Productsup first.")
        elif not not_running:
            self._start_button.setToolTip("A pipeline is already running.")
        else:
            self._start_button.setToolTip(
                "Check at least one channel, site, or project first."
            )

        # Persistent reason next to Start for the signed-in cases; "Not
        # signed in" is already stated by the session badge.
        reason = ""
        if has_creds and logged_in and not enabled:
            if not not_running:
                reason = "Run in progress"
            elif not has_selection:
                reason = "Select a channel"
        self._start_reason.setText(reason)
        self._start_reason.setVisible(bool(reason))

    def _pending_unloaded_container_count(self) -> int:
        """Checked projects/sites whose channels load only when Start runs."""
        pending = 0
        root = self._tree.invisibleRootItem()
        for i in range(root.childCount()):
            project_item = root.child(i)
            info = project_item.data(0, Qt.UserRole) or {}
            if info.get("type") != "project":
                continue
            if (
                project_item.checkState(0) == Qt.Checked
                and not info.get("loaded")
            ):
                pending += 1
                continue
            for j in range(project_item.childCount()):
                site_item = project_item.child(j)
                site_info = site_item.data(0, Qt.UserRole) or {}
                if (
                    site_info.get("type") == "site"
                    and site_item.checkState(0) == Qt.Checked
                    and not site_info.get("loaded")
                ):
                    pending += 1
        return pending

    def _update_selection_count(
        self, count: int, pending: int = 0
    ) -> None:
        label = getattr(self, "_selection_count", None)
        if label is None:
            return
        text = f"{count} selected"
        if pending:
            text += f" + {pending} unloaded"
        label.setText(text)
        _set_style_property(label, "active", count > 0 or pending > 0)
        skipped = self._count_skipped_inactive_checked()
        if skipped:
            sel_noun = _plural(count, "channel")
            skip_noun = _plural(skipped, "channel")
            tip = (
                f"{count} {sel_noun} will run; {skipped} checked inactive "
                f"{skip_noun} hidden by ACTIVE ONLY."
            )
        else:
            tip = SELECTION_COUNT_TIP
        if pending:
            noun = _plural(pending, "project/site", "projects/sites")
            tip += (
                f" {pending} checked unloaded {noun} will add channels "
                "when the run starts."
            )
        label.setToolTip(tip)

    def _on_start_clicked(self) -> None:

        # Prevent double-clicks from starting multiple workers
        if self._worker is not None or self._fetching_worker:
            return

        selections = self._collect_selections()

        unloaded_sites = []
        unloaded_projects = []

        root = self._tree.invisibleRootItem()
        for i in range(root.childCount()):
            proj_item = root.child(i)
            proj_info = proj_item.data(0, Qt.UserRole) or {}
            if proj_info.get("type") != "project":
                continue

            if proj_item.checkState(0) == Qt.Checked and not proj_info.get("loaded"):
                unloaded_projects.append(proj_info.get("data"))
                continue

            for j in range(proj_item.childCount()):
                site_item = proj_item.child(j)
                site_info = site_item.data(0, Qt.UserRole) or {}
                if site_info.get("type") == "site":
                    if site_item.checkState(0) == Qt.Checked and not site_info.get(
                        "loaded"
                    ):
                        unloaded_sites.append(
                            (site_info.get("data"), proj_info.get("data"))
                        )

        if not selections and not unloaded_projects and not unloaded_sites:
            _information(
                self,
                "No channels",
                "Please check at least one channel, site, or project first.",
            )
            return

        rulebox_stages: list[str] = []
        if self._rulebox_check.isChecked():
            rulebox_stages.append("export")
            if self._rulebox_inter_check.isChecked():
                rulebox_stages.append("intermediate")
        rulebox_attrs = tuple(
            part.strip()
            for part in self._rulebox_attrs_edit.text().split(",")
            if part.strip()
        )
        rulebox_attr_match = (
            str(self._rulebox_attr_match_combo.currentData() or "exact")
        )
        opts = PipelineOptions(
            out_dir=Path(
                self._out_edit.text().strip()
                or resolve_path(section("paths")["out_dir"])
            ),
            refresh=self._refresh_check.isChecked(),
            rulebox_stages=tuple(rulebox_stages),
            rulebox_attrs=rulebox_attrs,
            rulebox_attr_match=rulebox_attr_match,
            group_by_site=self._group_site_check.isChecked(),
            site_rule_mapping_only=self._site_mapping_check.isChecked(),
        )
        self._active_reports_dir = opts.report_dir
        self._active_group_by_site = opts.group_by_site
        self._cancel_requested = False

        self._start_button.setEnabled(False)
        self._cancel_button.setEnabled(True)
        self._set_status_value("Fetching channels…", "running")

        if unloaded_projects or unloaded_sites:
            self._log("INFO", "Fetching channels for unloaded nodes…")
            self._fetching_worker = True
            self._refresh_start_enabled()
            fetch_cancel = threading.Event()
            self._fetch_cancel_event = fetch_cancel
            fetch_worker = _ApiWorker(
                self._fetch_unloaded_selections,
                selections,
                unloaded_projects,
                unloaded_sites,
                fetch_cancel,
                self._active_only_enabled(),
            )
            self._fetch_worker = fetch_worker
            fetch_worker.loaded.connect(
                lambda final_selections, opts=opts: (
                    self._on_fetch_channels_loaded(final_selections, opts)
                )
            )
            fetch_worker.failed.connect(self._on_fetch_channels_failed)
            fetch_worker.cancelled.connect(self._on_fetch_channels_cancelled)
            fetch_worker.finished.connect(
                lambda w=fetch_worker: self._release_worker(w)
            )
            self._api_workers.append(fetch_worker)
            fetch_worker.start()
        else:
            self._begin_pipeline(selections, opts)

    def _fetch_unloaded_selections(
        self,
        current_sels,
        unloaded_projects,
        unloaded_sites,
        cancel_event: threading.Event | None = None,
        active_only: bool = False,
    ) -> list:
        """Helper called in a background thread to fetch missing channels."""
        if self._client is None:
            raise RuntimeError("API client is not initialized.")

        def check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise _FetchCancelled()

        existing_ids = {s.channel_id for s in current_sels}

        for project in unloaded_projects:
            check_cancelled()
            sites = self._client.list_sites(project.id)
            check_cancelled()
            for site in sites:
                channels = self._client.list_channels(site, project)
                check_cancelled()
                for ch in channels:
                    self._channel_cache[ch.id] = ch
                    if active_only and not ch.active:
                        continue
                    if ch.id not in existing_ids:
                        current_sels.append(ch.to_selection(self._dataflow_base_url))
                        existing_ids.add(ch.id)

        for site, project in unloaded_sites:
            check_cancelled()
            channels = self._client.list_channels(site, project)
            check_cancelled()
            for ch in channels:
                self._channel_cache[ch.id] = ch
                if active_only and not ch.active:
                    continue
                if ch.id not in existing_ids:
                    current_sels.append(ch.to_selection(self._dataflow_base_url))
                    existing_ids.add(ch.id)

        check_cancelled()
        return current_sels

    def _on_fetch_channels_loaded(self, selections, opts: PipelineOptions) -> None:
        """Start the pipeline once unloaded channel selection completes."""
        self._fetch_worker = None
        cancel = self._fetch_cancel_event
        self._fetch_cancel_event = None
        if cancel is not None and cancel.is_set():
            # Cancel was clicked after the API calls finished but before
            # this queued signal was handled.
            self._on_fetch_channels_cancelled()
            return
        self._begin_pipeline(selections, opts)

    def _on_fetch_channels_cancelled(self) -> None:
        """Restore UI state after cancelling the unloaded-node fetch."""
        self._fetching_worker = False
        self._fetch_worker = None
        self._fetch_cancel_event = None
        self._cancel_requested = False
        self._log("INFO", "Cancelled while fetching channels.")
        self._set_status_value("Cancelled", "ready")
        self._cancel_button.setEnabled(False)
        self._refresh_start_enabled()

    def _on_fetch_channels_failed(self, error_msg: str) -> None:
        """Restore UI state if the background API fetch fails."""

        self._fetching_worker = False
        self._fetch_worker = None
        self._fetch_cancel_event = None
        self._cancel_requested = False

        self._log("ERROR", f"Failed to fetch unloaded nodes: {error_msg}")
        self._set_status_value("Fetch failed", "error")
        self._cancel_button.setEnabled(False)
        self._refresh_start_enabled()
        _warning(
            self, "Fetch Error", f"Failed to load channels:\n{error_msg}"
        )

    def _begin_pipeline(
        self,
        selections: list[Selection],
        opts: PipelineOptions,
        *,
        retry: bool = False,
    ) -> None:
        """Start the actual pipeline after selections are finalized."""
        self._fetching_worker = False

        if not selections:
            self._cancel_button.setEnabled(False)
            self._set_status_value("Ready", "ready")
            self._refresh_start_enabled()
            _information(
                self, "No channels", "No channels found to process."
            )
            return

        self._cancel_requested = False
        self._auth_failure_seen = False
        self._active_reports_dir = opts.report_dir
        self._active_group_by_site = opts.group_by_site
        self._active_run_options = opts
        self._run_started_at = time.monotonic()
        self._start_button.setEnabled(False)
        self._cancel_button.setEnabled(True)

        prefix = "Retrying failed channels" if retry else "Starting pipeline"
        self._log_view.clear()
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(True)
        self._progress_label.setText(
            _progress_count(0, len(selections), "channel")
        )
        self._progress_label.setVisible(True)
        self._set_status_value("Running", "running")
        if not retry:
            skipped = self._count_skipped_inactive_checked()
            if skipped:
                noun = _plural(skipped, "channel")
                self._log(
                    "INFO",
                    f"Active only: skipped {skipped} inactive {noun}.",
                )
        self._log(
            "INFO",
            f"{prefix}: {len(selections)} channel(s), "
            f"out_dir={opts.out_dir}, refresh={opts.refresh}, "
            f"rulebox={'+'.join(opts.rulebox_stages) or 'off'}"
            + (
                f" ({opts.rulebox_attr_match}: "
                f"{', '.join(opts.rulebox_attrs)})"
                if opts.rulebox_attrs
                else ""
            ),
        )

        self._worker = PipelineWorker(selections, opts)
        self._refresh_start_enabled()
        self._worker.stage_changed.connect(self._on_stage)
        self._worker.progress.connect(self._on_progress)
        self._worker.rulebox_progress.connect(self._on_rulebox_progress)
        self._worker.result_ready.connect(self._on_result)
        self._worker.warning.connect(self._on_pipeline_warning)
        self._worker.succeeded.connect(self._on_succeeded)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._on_worker_finished)

        self._worker.start()

    # -- login ---------------------------------------------------------

    def _refresh_login_button(self) -> None:
        """Update the sign-in button, session badge and their tooltips."""
        session_active = self._session_ok
        not_connected = self._not_connected()
        if session_active:
            self._login_button.setToolTip(
                "Session is active. Click to sign in again."
            )
        else:
            self._login_button.setToolTip("Sign in to Productsup.")
        if not_connected:
            badge_text = "Not connected"
            badge_tip = (
                self._projects_error
                or "Credentials are missing or invalid."
            )
        elif session_active:
            badge_text = "● Signed in"
            badge_tip = "Productsup session is active."
        else:
            badge_text = "○ Not signed in"
            badge_tip = "No active Productsup session."
        self._login_button.setText("Sign in")
        self._session_badge.setText(badge_text)
        self._session_badge.setToolTip(badge_tip)
        _set_style_property(self._login_button, "flat", session_active)
        _set_style_property(
            self._login_button, "secondary", not session_active
        )
        _set_style_property(
            self._session_badge,
            "signedIn",
            session_active and not not_connected,
        )

    def _on_login_clicked(self) -> None:
        # Clean up any stale worker from a previous run BEFORE creating
        # the new one, so its queued signals cannot reach the handlers
        # and clobber the worker we are about to create.
        if self._login_worker is not None:
            if self._login_worker.isRunning():
                _information(
                    self,
                    "Sign-in in progress",
                    "A sign-in is already in progress.",
                )
                return
            old = self._login_worker
            self._login_worker = None
            self._drop_login_worker(old)
            old.wait(1000)
            old.deleteLater()

        auth_file = default_auth_file()
        saved_email = ""
        saved_password = ""
        try:
            saved = secret_store.load_saved_login()
        except secret_store.SecretStoreError as exc:
            saved = None
            self._log("WARNING", f"Saved password ignored: {exc}")
        if saved:
            saved_email, saved_password = saved
        self._log(
            "INFO",
            f"Sign in verification page: {pu_login.DEFAULT_URL}",
        )
        worker = LoginWorker(auth_file, parent=self)
        dialog = LoginDialog(
            worker,
            initial_email=saved_email or self._last_login_email,
            initial_password=saved_password,
            parent=self,
        )
        worker.finished_ok.connect(self._on_login_finished)
        worker.failed.connect(self._on_login_failed)
        self._login_worker = worker
        self._login_dialog = dialog
        result = dialog.exec()
        self._login_dialog = None

        if result != QDialog.Accepted:
            # User closed the dialog (or login failed) before success.
            # Stop the worker if it is still waiting for input; network
            # requests already in flight finish on their own.
            if worker.isRunning():
                self._drop_login_worker(worker)
                worker.blockSignals(True)
                worker.cancel()
                worker.wait(2000)
        dialog.deleteLater()

    @staticmethod
    def _drop_login_worker(worker: LoginWorker) -> None:
        """Disconnect every signal from a stale worker."""
        with warnings.catch_warnings():
            # PySide warns when a signal has no connections left; that is
            # expected for a worker whose dialog was already destroyed.
            warnings.simplefilter("ignore", RuntimeWarning)
            for signal in (
                worker.step_required,
                worker.finished_ok,
                worker.failed,
            ):
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):
                    pass

    def _on_login_finished(self, payload) -> None:
        # Do NOT clear self._login_worker here. The worker object stays
        # referenced until _on_login_clicked is called for the next
        # login; that method handles disconnect + deleteLater.
        if isinstance(payload, dict):
            auth_file = payload.get("auth_file")
            message = payload.get("message", "")
            email = payload.get("email", "")
            cookies = payload.get("cookies") or ()
        else:
            auth_file = payload
            message = ""
            email = ""
            cookies = ()
        if email:
            self._last_login_email = email
        self._log("INFO", message or f"Session saved to {auth_file}")
        if email:
            self._log("INFO", f"Signed in as {email}")
        self._session_ok = True
        self._refresh_login_button()
        running = self._worker is not None or self._fetching_worker
        client_ready = self._client is not None
        if not client_ready:
            self._log(
                "WARNING",
                "Signed in, but the API client is not ready; "
                "check config/credentials.json.",
            )
            if not running:
                self._set_status_value("Not connected", "error")
        elif not running:
            self._set_status_value("Ready", "ready")
        remember_note = ""
        if self._login_dialog is not None:
            ok, note = self._login_dialog.persist_credentials(email)
            if note:
                self._log("INFO" if ok else "WARNING", note)
                if ok:
                    remember_note = note
            self._login_dialog.accept()
        # Only reload the tree if it is empty; otherwise preserve the
        # user's existing expansion and selection state.
        if self._tree.topLevelItemCount() == 0:
            self._load_projects()
        self._refresh_start_enabled()

        lines = ["Signed in."]
        if email:
            lines.append(f"Signed in as {email}.")
        if cookies:
            lines.append(f"Saved {len(cookies)} session cookie(s) to {auth_file}.")
        if message:
            lines.append(message)
        if not client_ready:
            lines.append(
                "The API client is not ready; check "
                "config/credentials.json before starting a run."
            )
        if remember_note:
            lines.append(remember_note)
        summary = "\n".join(lines)
        QTimer.singleShot(
            0,
            lambda: _information(self, "Signed in", summary),
        )

    def _on_login_failed(self, message: str) -> None:
        # Do NOT clear self._login_worker here; see _on_login_finished.
        self._log("ERROR", f"Sign in failed: {message}")
        self._refresh_login_button()
        self._refresh_start_enabled()

        # Close the dialog if it is still open. If the worker failed
        # before the user confirmed, exec() is still blocking and must
        # be released here.
        if self._login_dialog is not None:
            self._login_dialog.reject()

        # Cancellation is not an error worth a popup.
        if "cancelled" in message.lower():
            return

        _warning(self, "Sign in failed", message)

    def _on_cancel_clicked(self) -> None:
        if self._worker is not None:
            self._cancel_requested = True
            self._worker.cancel()
            self._cancel_button.setEnabled(False)
            self._set_status_value("Cancelling…", "running")
            self._log("INFO", "Cancel requested.")
            return
        if self._fetching_worker and self._fetch_cancel_event is not None:
            self._cancel_requested = True
            self._fetch_cancel_event.set()
            self._cancel_button.setEnabled(False)
            self._set_status_value("Cancelling…", "running")
            self._log("INFO", "Cancel requested.")

    def _on_stage(self, stage: str) -> None:
        labels = {
            STAGE_FETCHING: "Fetching HTML",
            STAGE_PARSING: "Parsing HTML",
            STAGE_WRITING: "Writing report",
            STAGE_DONE: "Done",
        }
        self._log("INFO", f"Stage: {stage}")
        if self._cancel_requested:
            # Keep the "Cancelling…" status until the worker reports back;
            # pipeline stage signals still fire after a cancel request.
            return
        if stage == STAGE_DONE:
            self._set_status_value(labels[stage], "done")
        else:
            self._set_status_value(labels.get(stage, stage), "running")

    def _on_progress(
        self,
        done: int,
        total: int,
        selection: Selection,
        status: str,
    ) -> None:
        pct = int(done * 100 / total) if total > 0 else 0
        self._progress_bar.setValue(pct)
        self._progress_label.setText(_progress_count(done, total, "channel"))
        if status == "written" and not self._cancel_requested:
            self._set_status_value("Writing", "running")
        self._log(
            "INFO",
            f"[{status}] {selection.channel_name} " f"(id={selection.channel_id})",
        )

    def _on_rulebox_progress(
        self,
        done_feeds: int,
        total_feeds: int,
        done_requests: int,
        total_requests: int,
        message: str,
    ) -> None:
        if total_requests > 0:
            pct = int(done_requests * 100 / total_requests)
            self._progress_bar.setValue(max(0, min(100, pct)))
        self._progress_label.setText(
            f"{_progress_count(done_feeds, total_feeds, 'feed')} · "
            f"{_progress_count(done_requests, total_requests, 'request')}"
        )
        status_text = "Rulebox"
        if self._status_value.text() != status_text:
            self._set_status_value(status_text, "running")
        if message:
            if pu_session.is_auth_failure_message(message):
                self._auth_failure_seen = True
            self._log_prefixed(message)

    def _log_prefixed(self, message: str, default_level: str = "INFO") -> None:
        level = default_level
        text = message
        if message.startswith("[WARN] "):
            level, text = "WARNING", message[len("[WARN] ") :]
        elif message.startswith("[INFO] "):
            level, text = "INFO", message[len("[INFO] ") :]
        self._log(level, text)

    def _on_pipeline_warning(self, message: str) -> None:
        if pu_session.is_auth_failure_message(message):
            self._auth_failure_seen = True
        self._log_prefixed(message, "WARNING")

    def _on_result(self, result) -> None:
        sel = result.selection
        if result.error:
            if result.cancelled:
                self._log(
                    "INFO",
                    f"{sel.channel_name} ({sel.channel_id}): cancelled",
                )
            else:
                self._log(
                    "ERROR",
                    f"{sel.channel_name} ({sel.channel_id}): {result.error}",
                )
        else:
            rows = len(result.rows or [])
            cols = 6 if result.has_export else 4
            # Twig rows are appended after this callback, so say so explicitly.
            note = (
                " (twig refs not included)"
                if twig.has_text_template(result.rows)
                else ""
            )
            self._log(
                "INFO",
                f"{sel.channel_name} ({sel.channel_id}): "
                f"{rows} rows, {cols} cols{note}",
            )

    def _on_succeeded(self, results, report_paths) -> None:
        succeeded = sum(1 for r in results if r.succeeded)
        cancelled = sum(1 for r in results if r.cancelled)
        failed = len(results) - succeeded - cancelled
        failed_results = [r for r in results if r.error and not r.cancelled]
        started_at = self._run_started_at
        # Snapshot run context before any dialog opens: the worker's
        # finished signal can be delivered while a modal box is open and
        # clears the active-* fields.
        run_opts = self._active_run_options
        group_by_site = self._active_group_by_site
        reports_dir = (
            self._active_reports_dir
            if self._active_reports_dir is not None
            else Path(
                self._out_edit.text().strip()
                or resolve_path(section("paths")["out_dir"])
            )
            / "reports"
        )
        if cancelled:
            self._log(
                "INFO",
                f"Pipeline done: {succeeded} succeeded / {cancelled} cancelled "
                f"/ {failed} failed.",
            )
        else:
            self._log(
                "INFO",
                f"Pipeline done: {succeeded} succeeded / {failed} failed.",
            )

        root_reports = []
        if report_paths:
            root_reports = [
                path for path in report_paths if path.parent == reports_dir
            ]
            self._log(
                "INFO",
                f"Reports: {reports_dir}  ({len(report_paths)} file(s))",
            )
            for path in root_reports:
                self._log("INFO", f"Summary: {path}")

        if failed > 0:
            error_file = reports_dir / ERRORS_FILENAME
            self._log(
                "WARNING",
                f"{failed} channel(s) failed. See {error_file}",
            )
        elif cancelled > 0:
            self._log("INFO", f"{cancelled} channel(s) cancelled.")

        if results:
            self._progress_bar.setValue(100)
            self._progress_label.setText(
                _progress_count(len(results), len(results), "channel")
            )
        elapsed = (
            _format_elapsed(time.monotonic() - started_at)
            if started_at is not None
            else ""
        )
        if failed > 0 and succeeded == 0 and cancelled == 0:
            base, status_kind = "Failed", "error"
        elif failed > 0:
            base, status_kind = f"Done · {failed} failed", "warning"
        elif cancelled > 0 and succeeded == 0:
            base, status_kind = "Cancelled", "ready"
        elif cancelled > 0:
            base, status_kind = f"Done · {cancelled} cancelled", "done"
        else:
            base, status_kind = "Done", "done"
        self._set_status_value(
            f"{base} · {elapsed}" if elapsed else base, status_kind
        )

        auth_failures = [
            r
            for r in results
            if r.error
            and not r.cancelled
            and pu_session.is_auth_failure_message(r.error)
        ]
        if auth_failures or self._auth_failure_seen:
            detail = (
                f"{len(auth_failures)} channel(s) failed with an "
                "authentication error (sign-in redirect / 401 / 403).\n\n"
                if auth_failures
                else "A dataflow request was redirected to the sign-in page "
                "or rejected by the server.\n\n"
            )
            answer = _question(
                self,
                "Session may have expired",
                f"{detail}"
                "The Productsup session may have expired.\n\n"
                "Sign in again now?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                self._session_ok = False
                self._refresh_login_button()
                self._refresh_start_enabled()
                self._on_login_clicked()
                return

        actions: list[tuple[str, str]] = []
        if failed_results and run_opts is not None:
            actions.append(("retry", "Retry failed"))
        actions.append(("open", "Open reports folder"))

        if report_paths:
            root_note = ""
            if root_reports:
                layout = (
                    "project/site subfolders"
                    if group_by_site is not False
                    else "project subfolders"
                )
                root_note = (
                    f"\n\n(Channel reports are in {layout}; "
                    + ", ".join(path.name for path in root_reports)
                    + " is in the root directory.)"
                )
            msg = (
                f"{len(report_paths)} report file(s) written to:\n"
                f"{reports_dir}{root_note}"
            )
            if failed > 0:
                msg += (
                    f"\n\n{failed} channel(s) failed. "
                    f"See {ERRORS_FILENAME} in the root directory."
                )
                if failed_results:
                    msg += "\n" + _format_failed_channels(failed_results)
            if cancelled > 0:
                msg += f"\n\n{cancelled} channel(s) cancelled."
                title = "Cancelled" if failed == 0 else "Run cancelled"
            else:
                title = "Reports ready"
            choice = _information_with_actions(self, title, msg, actions)
            self._handle_result_action(
                choice, failed_results, run_opts, reports_dir
            )
        elif cancelled > 0 and failed == 0:
            _information(
                self,
                "Cancelled",
                f"Run cancelled: {cancelled} channel(s) were cancelled "
                f"and no reports were written.",
            )
        elif failed > 0:
            msg = (
                f"All {failed} channel(s) failed.\n"
                f"See {ERRORS_FILENAME} in:\n{reports_dir}"
            )
            if failed_results:
                msg += "\n\n" + _format_failed_channels(failed_results)
            if cancelled > 0:
                msg += f"\n\n{cancelled} channel(s) cancelled."
            choice = _warning_with_actions(
                self, "All channels failed", msg, actions
            )
            self._handle_result_action(
                choice, failed_results, run_opts, reports_dir
            )

    def _handle_result_action(
        self,
        choice: str | None,
        failed_results: list,
        run_opts: PipelineOptions | None,
        reports_dir: Path,
    ) -> None:
        if choice == "open":
            self._open_reports_folder(reports_dir)
        elif choice == "retry":
            self._queue_retry(failed_results, run_opts)

    def _queue_retry(
        self, failed_results: list, opts: PipelineOptions | None
    ) -> None:
        selections = [
            r.selection for r in failed_results if r.selection is not None
        ]
        if not selections or opts is None:
            return
        self._pending_retry = (selections, opts)
        # If the worker's finished signal already ran while the result
        # dialog was open, start the retry on the next event-loop turn;
        # otherwise _on_worker_finished starts it.
        if self._worker is None:
            QTimer.singleShot(0, self._start_pending_retry)

    def _start_pending_retry(self) -> None:
        retry = self._pending_retry
        if retry is None:
            return
        self._pending_retry = None
        if self._worker is not None or self._fetching_worker:
            return
        selections, opts = retry
        self._begin_pipeline(selections, opts, retry=True)

    def _open_reports_folder(self, reports_dir: Path) -> None:
        if not reports_dir.is_dir():
            _warning(
                self,
                "Reports folder not found",
                f"The reports folder does not exist:\n{reports_dir}",
            )
            return
        if not _open_local_folder(reports_dir):
            _warning(
                self,
                "Could not open reports folder",
                f"The system file manager could not open:\n{reports_dir}",
            )

    def _on_failed(self, message: str) -> None:
        self._log("ERROR", message)
        self._set_status_value("Failed", "error")
        _warning(self, "Pipeline failed", message)

    def _on_worker_finished(self) -> None:
        self._cancel_button.setEnabled(False)
        self._worker = None
        self._cancel_requested = False
        self._active_reports_dir = None
        self._active_group_by_site = None
        self._active_run_options = None
        self._run_started_at = None
        self._progress_bar.setVisible(False)
        self._progress_label.setVisible(False)
        self._refresh_start_enabled()
        if self._pending_retry is not None:
            QTimer.singleShot(0, self._start_pending_retry)

    # -- activity log ---------------------------------------------------

    def _update_log_actions(self) -> None:
        has_text = bool(self._log_view.toPlainText().strip())
        self._log_copy_button.setEnabled(has_text)
        self._log_clear_button.setEnabled(has_text)

    def _on_copy_log_clicked(self) -> None:
        text = self._log_view.toPlainText()
        if text.strip():
            QApplication.clipboard().setText(text)

    def _on_clear_log_clicked(self) -> None:
        self._log_view.clear()

    def _log(self, level: str, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_view.appendPlainText(f"[{ts}] [{level}] {redact_token(message)}")

    def _set_status_value(self, text: str, status: str) -> None:
        self._status_value.setText(text)
        _set_style_property(self._status_value, "status", status)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._save_ui_state()
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(5000)
        if self._login_worker is not None and self._login_worker.isRunning():
            self._login_worker.blockSignals(True)
            self._login_worker.cancel()
            self._login_worker.wait(5000)
        for worker in list(self._api_workers):
            if worker.isRunning():
                worker.wait(2000)
        super().closeEvent(event)
