from __future__ import annotations

import sys
import threading
import warnings
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core import api as pu_api
from core import login as pu_login
from core import secret_store
from core import session as pu_session
from core import twig
from core.credentials import CredentialsError, load_credentials, redact_token
from core.models import (
    Channel,
    PipelineOptions,
    Project,
    Selection,
    Site,
)
from core.pipeline import STAGE_DONE, STAGE_FETCHING, STAGE_PARSING, STAGE_WRITING
from core.reporter import ERRORS_FILENAME
from core.settings import resolve_path, section

from .worker import PipelineWorker

APP_TITLE = "attrMapGetter"
APP_SUBTITLE = "Batch fetch and parse Productsup dataflow attributes"
APP_VERSION = "v0.1.0"
APP_USER_MODEL_ID = "Kell.AttrMapGetter"


def _app_icon() -> QIcon:
    """Load the application icon (multi-size ICO plus PNG fallback)."""
    icon_dir = Path(__file__).resolve().parent / "icons"
    icon = QIcon()
    for name in ("app.ico", "app.png"):
        path = icon_dir / name
        if path.exists():
            icon.addFile(str(path))
    return icon


def _build_message_box(
    parent: QWidget | None,
    icon: QMessageBox.Icon,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButtons = QMessageBox.Ok,
    default: QMessageBox.StandardButton = QMessageBox.NoButton,
) -> QMessageBox:
    """Create a QMessageBox that explicitly carries the app window icon."""
    box = QMessageBox(parent)
    box.setWindowIcon(_app_icon())
    box.setIcon(icon)
    box.setWindowTitle(title)
    box.setText(text)
    box.setStandardButtons(buttons)
    if default != QMessageBox.NoButton:
        box.setDefaultButton(default)
    return box


def _show_message(
    parent: QWidget | None,
    icon: QMessageBox.Icon,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButtons = QMessageBox.Ok,
    default: QMessageBox.StandardButton = QMessageBox.NoButton,
) -> QMessageBox.StandardButton:
    box = _build_message_box(parent, icon, title, text, buttons, default)
    box.exec()
    clicked = box.clickedButton()
    if clicked is None:
        return QMessageBox.NoButton
    return box.standardButton(clicked)


def _warning(
    parent: QWidget | None, title: str, text: str
) -> QMessageBox.StandardButton:
    return _show_message(parent, QMessageBox.Warning, title, text)


def _information(
    parent: QWidget | None, title: str, text: str
) -> QMessageBox.StandardButton:
    return _show_message(parent, QMessageBox.Information, title, text)


def _question(
    parent: QWidget | None,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButtons = QMessageBox.Yes | QMessageBox.No,
    default: QMessageBox.StandardButton = QMessageBox.No,
) -> QMessageBox.StandardButton:
    return _show_message(parent, QMessageBox.Question, title, text, buttons, default)


def _set_windows_app_user_model_id() -> None:
    """Give the process its own taskbar identity when run via python.exe."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            APP_USER_MODEL_ID
        )
    except Exception:  # noqa: BLE001
        pass


def _make_card(title: str, icon_name: str = "") -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setProperty("card", True)

    layout = QVBoxLayout(card)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)

    # Header container
    header_widget = QWidget()
    header_layout = QHBoxLayout(header_widget)
    header_layout.setContentsMargins(20, 16, 20, 8)
    header_layout.setSpacing(8)

    if icon_name:
        icon_label = QLabel()
        icon_path = Path(__file__).resolve().parent / "icons" / f"{icon_name}.svg"
        if icon_path.exists():
            pixmap = QIcon(str(icon_path)).pixmap(16, 16)
            icon_label.setPixmap(pixmap)
            icon_label.setFixedSize(16, 16)
            icon_label.setAlignment(Qt.AlignCenter)
            header_layout.addWidget(icon_label, 0, Qt.AlignVCenter)

    title_label = QLabel(title)
    title_label.setProperty("panelTitle", True)
    title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    header_layout.addWidget(title_label, 0, Qt.AlignVCenter)

    header_layout.addStretch()

    layout.addWidget(header_widget)
    return card, layout


def _make_flat_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setProperty("flat", True)
    return button


def _make_secondary_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setProperty("secondary", True)
    return button


class _ApiWorker(QThread):
    loaded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, *args, parent=None):
        super().__init__(parent)
        self._fn = fn
        self._args = args

    def run(self) -> None:  # noqa: D401
        try:
            result = self._fn(*self._args)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(redact_token(f"{type(exc).__name__}: {exc}"))
            return
        self.loaded.emit(result)


class LoginWorker(QThread):
    """Drive core.login.LoginFlow off the GUI thread."""

    step_required = Signal(object)  # LoginStep
    finished_ok = Signal(object)  # dict: auth_file / message / cookies / email
    failed = Signal(str)

    def __init__(self, auth_file: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._auth_file = auth_file
        self._email = ""
        self._password: str | None = None
        self._answer: tuple[str, ...] | None = None
        self._answer_ready = threading.Event()
        self._cancelled = threading.Event()

    @property
    def email(self) -> str:
        return self._email

    def set_credentials(self, email: str, password: str) -> None:
        self._email = email.strip()
        self._password = password

    def submit_login(self, email: str, password: str) -> None:
        self._email = email.strip()
        self._answer = ("login", self._email, password)
        self._answer_ready.set()

    def submit_value(self, value: str) -> None:
        self._answer = ("value", value)
        self._answer_ready.set()

    def cancel(self) -> None:
        self._cancelled.set()
        self._answer = None
        self._answer_ready.set()

    def _request(self, step: pu_login.LoginStep) -> tuple[str, ...] | None:
        if self._cancelled.is_set():
            return None
        self._answer_ready.clear()
        if self._cancelled.is_set():
            return None
        self.step_required.emit(step)
        self._answer_ready.wait()
        self._answer_ready.clear()
        answer = self._answer
        self._answer = None
        return answer

    def run(self) -> None:  # noqa: D401
        flow = pu_login.LoginFlow(
            url=pu_login.DEFAULT_URL,
            out=self._auth_file,
            remember=True,
            email=self._email or None,
        )
        try:
            step = flow.start()
            while step.kind not in ("done", "error"):
                if self._cancelled.is_set():
                    return
                # Use the credentials collected on the first screen directly
                # when Keycloak asks for them without an error.
                if step.kind == "username" and not step.error and self._email:
                    step = flow.submit(self._email)
                    continue
                if (
                    step.kind == "password"
                    and not step.error
                    and self._password is not None
                ):
                    if self._email:
                        flow.set_email(self._email)
                    password = self._password
                    self._password = None
                    step = flow.submit(password)
                    continue

                answer = self._request(step)
                if answer is None or self._cancelled.is_set():
                    return
                if answer[0] == "login":
                    _tag, email, password = answer
                    self._email = email
                    if step.kind == "username":
                        self._password = password
                        step = flow.submit(email)
                    else:
                        flow.set_email(email)
                        step = flow.submit(password)
                else:
                    step = flow.submit(answer[1])
        except Exception as exc:  # noqa: BLE001
            if not self._cancelled.is_set():
                self.failed.emit(f"{type(exc).__name__}: {exc}")
            return

        if self._cancelled.is_set():
            return
        if step.kind == "error":
            self.failed.emit(step.error or step.message or "Login failed")
            return
        self.finished_ok.emit(
            {
                "auth_file": self._auth_file,
                "message": step.message,
                "cookies": step.cookies,
                "email": self._email,
            }
        )


class LoginDialog(QDialog):
    """
    Modal two-step login dialog (email + password, then authenticator code).

    The worker drives `core.login.LoginFlow`; this dialog only collects the
    current step and reports errors.
    """

    def __init__(
        self,
        worker: LoginWorker,
        initial_email: str = "",
        initial_password: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._worker = worker
        self._started = False
        self._mode = "login"
        self._effective_password = ""
        self._worker.step_required.connect(self.show_step)
        self.setWindowTitle("Login to Productsup")
        self.setWindowIcon(_app_icon())
        self.setModal(True)
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self._heading = QLabel("Login to Productsup")
        self._heading.setWordWrap(True)
        layout.addWidget(self._heading)

        self._hint = QLabel("Enter your Productsup email and password.")
        self._hint.setWordWrap(True)
        layout.addWidget(self._hint)

        # -- email + password panel -------------------------------------
        self._login_panel = QWidget(self)
        login_form = QFormLayout(self._login_panel)
        login_form.setContentsMargins(0, 0, 0, 0)
        login_form.setSpacing(8)

        self._email_edit = QLineEdit(initial_email)
        self._email_edit.setPlaceholderText("name@company.com")
        self._password_edit = QLineEdit()
        self._password_edit.setEchoMode(QLineEdit.Password)
        self._password_edit.setPlaceholderText("Password")
        if initial_password:
            self._password_edit.setText(initial_password)
        self._show_password = QCheckBox("Show password")
        self._show_password.toggled.connect(self._on_show_password)
        self._remember_password_check = QCheckBox(
            "Remember password on this computer"
        )
        self._remember_password_check.setToolTip(
            "Encrypted with Windows DPAPI; only your Windows user account "
            "on this machine can decrypt it."
        )
        self._remember_password_check.setChecked(secret_store.is_supported())
        self._remember_password_check.setVisible(secret_store.is_supported())

        login_form.addRow("Email", self._email_edit)
        login_form.addRow("Password", self._password_edit)
        login_form.addRow("", self._show_password)
        login_form.addRow("", self._remember_password_check)
        layout.addWidget(self._login_panel)

        # -- authenticator code panel -----------------------------------
        self._otp_panel = QWidget(self)
        otp_form = QFormLayout(self._otp_panel)
        otp_form.setContentsMargins(0, 0, 0, 0)
        otp_form.setSpacing(8)
        self._otp_edit = QLineEdit()
        self._otp_edit.setPlaceholderText("6-digit code")
        self._otp_edit.setMaxLength(12)
        otp_form.addRow("Code", self._otp_edit)
        layout.addWidget(self._otp_panel)

        # -- forced password reset panel --------------------------------
        self._reset_panel = QWidget(self)
        reset_form = QFormLayout(self._reset_panel)
        reset_form.setContentsMargins(0, 0, 0, 0)
        reset_form.setSpacing(8)
        self._new_password_edit = QLineEdit()
        self._new_password_edit.setEchoMode(QLineEdit.Password)
        self._new_password_edit.setPlaceholderText("New password")
        self._confirm_password_edit = QLineEdit()
        self._confirm_password_edit.setEchoMode(QLineEdit.Password)
        self._confirm_password_edit.setPlaceholderText("Confirm new password")
        self._show_reset_password = QCheckBox("Show new password")
        self._show_reset_password.toggled.connect(self._on_show_reset_password)
        reset_form.addRow("New password", self._new_password_edit)
        reset_form.addRow("Confirm password", self._confirm_password_edit)
        reset_form.addRow("", self._show_reset_password)
        layout.addWidget(self._reset_panel)

        # -- verification method chooser --------------------------------
        self._select_panel = QWidget(self)
        select_form = QFormLayout(self._select_panel)
        select_form.setContentsMargins(0, 0, 0, 0)
        select_form.setSpacing(8)
        self._select_combo = QComboBox()
        select_form.addRow("Method", self._select_combo)
        layout.addWidget(self._select_panel)

        self._status_label = QLabel("")
        self._status_label.setWordWrap(True)
        layout.addWidget(self._status_label)

        self._error_label = QLabel("")
        self._error_label.setWordWrap(True)
        self._error_label.setStyleSheet("color: #C62828;")
        layout.addWidget(self._error_label)

        buttons = QDialogButtonBox(self)
        self._primary_btn = buttons.addButton(
            "Login", QDialogButtonBox.AcceptRole
        )
        self._cancel_btn = buttons.addButton("Cancel", QDialogButtonBox.RejectRole)
        self._cancel_btn.clicked.connect(self.reject)
        self._primary_btn.clicked.connect(self._on_primary)
        layout.addWidget(buttons)

        self._email_edit.returnPressed.connect(self._on_primary)
        self._password_edit.returnPressed.connect(self._on_primary)
        self._otp_edit.returnPressed.connect(self._on_primary)
        self._new_password_edit.returnPressed.connect(self._on_primary)
        self._confirm_password_edit.returnPressed.connect(self._on_primary)

        self._show_panel("login")
        self._status_label.setVisible(False)
        self._error_label.setVisible(False)

        if initial_email:
            self._password_edit.setFocus()
        else:
            self._email_edit.setFocus()

    # -- worker -> dialog ----------------------------------------------

    def _clear_secrets(self) -> None:
        self._password_edit.clear()
        self._otp_edit.clear()
        self._new_password_edit.clear()
        self._confirm_password_edit.clear()
        self._effective_password = ""

    def persist_credentials(self, fallback_email: str = "") -> tuple[bool, str]:
        """Save or clear the saved login according to the checkbox state."""
        email = (
            self._worker.email
            or self._email_edit.text().strip()
            or fallback_email
        )
        # After a forced password reset the login password field still holds
        # the old password; prefer the latest password the user submitted.
        password = self._effective_password or self._password_edit.text()
        try:
            if self._remember_password_check.isChecked() and secret_store.is_supported():
                if email and password:
                    secret_store.save_saved_login(email, password)
                    return True, "Password saved securely (Windows DPAPI)."
                return False, "Password not saved: email or password is empty."
            secret_store.clear_saved_login()
            return True, ""
        except secret_store.SecretStoreError as exc:
            return False, f"Could not update saved password: {exc}"

    def accept(self) -> None:
        self._clear_secrets()
        super().accept()

    def reject(self) -> None:
        self._clear_secrets()
        super().reject()

    def show_step(self, step: pu_login.LoginStep) -> None:
        """Show the next input the worker is waiting for."""
        self._set_busy(False)
        self._set_error(step.error)

        if step.kind in ("username", "password"):
            self._show_panel("login")
            self._heading.setText("Login to Productsup")
            self._hint.setText("Enter your Productsup email and password.")
            self._primary_btn.setText("Login")
            if not self._email_edit.text().strip() and self._worker.email:
                self._email_edit.setText(self._worker.email)
            self._password_edit.clear()
            if self._email_edit.text().strip():
                self._password_edit.setFocus()
            else:
                self._email_edit.setFocus()
        elif step.kind == "otp":
            self._show_panel("otp")
            self._heading.setText("Two-factor authentication")
            self._hint.setText(
                "Enter the code from your authenticator app."
            )
            self._primary_btn.setText("Verify")
            self._otp_edit.clear()
            self._otp_edit.setFocus()
        elif step.kind == "password_reset":
            self._show_panel("password_reset")
            self._heading.setText("Reset password")
            self._hint.setText(
                "The platform requires you to set a new password before "
                "continuing. Enter the new password twice."
            )
            self._primary_btn.setText("Save password")
            self._new_password_edit.clear()
            self._confirm_password_edit.clear()
            self._new_password_edit.setFocus()
        elif step.kind == "select":
            self._show_panel("select")
            self._heading.setText("Choose verification method")
            self._hint.setText("Select how you want to verify your account.")
            self._primary_btn.setText("Continue")
            self._select_combo.clear()
            self._select_combo.addItems(list(step.options))
            self._select_combo.setFocus()

    # -- UI events ------------------------------------------------------

    def _show_panel(self, mode: str) -> None:
        self._mode = mode
        self._login_panel.setVisible(mode == "login")
        self._otp_panel.setVisible(mode == "otp")
        self._reset_panel.setVisible(mode == "password_reset")
        self._select_panel.setVisible(mode == "select")

    def _on_show_password(self, checked: bool) -> None:
        self._password_edit.setEchoMode(
            QLineEdit.Normal if checked else QLineEdit.Password
        )

    def _on_show_reset_password(self, checked: bool) -> None:
        mode = QLineEdit.Normal if checked else QLineEdit.Password
        self._new_password_edit.setEchoMode(mode)
        self._confirm_password_edit.setEchoMode(mode)

    def _set_error(self, message: str) -> None:
        self._error_label.setText(message)
        self._error_label.setVisible(bool(message))

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self._email_edit.setEnabled(not busy)
        self._password_edit.setEnabled(not busy)
        self._show_password.setEnabled(not busy)
        self._remember_password_check.setEnabled(not busy)
        self._otp_edit.setEnabled(not busy)
        self._new_password_edit.setEnabled(not busy)
        self._confirm_password_edit.setEnabled(not busy)
        self._show_reset_password.setEnabled(not busy)
        self._select_combo.setEnabled(not busy)
        self._primary_btn.setEnabled(not busy)
        if busy:
            self._set_error("")
            self._status_label.setText(message)
            self._status_label.setVisible(bool(message))
        else:
            self._status_label.setVisible(False)
            self._status_label.setText("")

    def _on_primary(self) -> None:
        if not self._primary_btn.isEnabled():
            return
        if self._mode == "login":
            email = self._email_edit.text().strip()
            password = self._password_edit.text()
            if not email:
                self._set_error("Please enter your email.")
                self._email_edit.setFocus()
                return
            if not password:
                self._set_error("Please enter your password.")
                self._password_edit.setFocus()
                return
            self._effective_password = password
            self._set_busy(True, "Verifying your account ...")
            if not self._started:
                self._started = True
                self._worker.set_credentials(email, password)
                self._worker.start()
            else:
                self._worker.submit_login(email, password)
        elif self._mode == "otp":
            code = self._otp_edit.text().strip()
            if not code:
                self._set_error("Please enter the authenticator code.")
                self._otp_edit.setFocus()
                return
            self._set_busy(True, "Verifying code ...")
            self._worker.submit_value(code)
        elif self._mode == "password_reset":
            new_password = self._new_password_edit.text()
            confirm = self._confirm_password_edit.text()
            if not new_password:
                self._set_error("Please enter a new password.")
                self._new_password_edit.setFocus()
                return
            if new_password != confirm:
                self._set_error("The two passwords do not match.")
                self._confirm_password_edit.setFocus()
                return
            self._effective_password = new_password
            self._set_busy(True, "Saving new password ...")
            self._worker.submit_value(new_password)
        elif self._mode == "select":
            if self._select_combo.count() == 0:
                self._set_error("No verification method available.")
                return
            self._set_busy(True, "Submitting ...")
            self._worker.submit_value(str(self._select_combo.currentIndex() + 1))


class AttrMapGetterWindow(QMainWindow):
    def __init__(self, opts: PipelineOptions | None = None) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(_app_icon())
        self.setObjectName("mainWindow")
        self.resize(1280, 800)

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

        self._suppress_changed = False
        self._suppress_expand = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._flush_search)
        self._api_workers: list[QThread] = []
        self._worker: PipelineWorker | None = None
        self._fetching_worker: bool = False
        # Directory the running worker actually writes to. Captured at
        # Start time so callbacks read the same value even if the user
        # edits the Options card mid-run.
        self._active_reports_dir: Path | None = None
        # Login state and worker.
        self._session_ok: bool = False
        self._last_login_email: str = ""
        self._login_worker: LoginWorker | None = None
        self._login_dialog: LoginDialog | None = None

        self._build_ui()
        self._apply_initial_options(opts)

        QTimer.singleShot(0, self._bootstrap)

    def _apply_initial_options(self, opts: PipelineOptions | None) -> None:
        """Apply CLI-provided options to the Options card widgets."""
        if opts is None:
            return
        self._refresh_check.setChecked(bool(opts.refresh))
        self._out_edit.setText(str(opts.out_dir))
        self._rulebox_attrs_edit.setText(", ".join(opts.rulebox_attrs or ()))
        match = "broad" if opts.rulebox_attr_match == "broad" else "exact"
        self._rulebox_attr_match_combo.setCurrentIndex(
            self._rulebox_attr_match_combo.findData(match)
        )

        stages = tuple(opts.rulebox_stages or ())
        master = bool(stages)
        intermediate = master and "intermediate" in stages
        # Block signals while setting initial state so the intermediate
        # confirmation dialog is not shown at startup; sync enabled state
        # explicitly afterwards.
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
        root.setContentsMargins(16, 0, 16, 16)
        root.setSpacing(0)

        root.addWidget(self._build_header())
        root.addWidget(self._build_splitter(), 1)
        root.addWidget(self._build_status_bar())

        self._refresh_start_enabled()

    def _build_header(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("headerFrame")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(8)

        title = QLabel(APP_TITLE)
        title.setObjectName("titleLabel")
        subtitle = QLabel(APP_SUBTITLE)
        subtitle.setObjectName("subtitleLabel")
        version = QLabel(APP_VERSION)
        version.setObjectName("versionLabel")

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(2)
        text_box.addWidget(title)
        text_box.addWidget(subtitle)

        self._start_button = QPushButton("Start")
        self._start_button.setProperty("primary", True)
        self._start_button.clicked.connect(self._on_start_clicked)

        self._login_button = QPushButton("Login")
        self._login_button.setProperty("secondary", True)
        self._login_button.clicked.connect(self._on_login_clicked)

        self._cancel_button = _make_secondary_button("Cancel")
        self._cancel_button.setEnabled(False)
        self._cancel_button.clicked.connect(self._on_cancel_clicked)

        layout.addLayout(text_box)
        layout.addStretch(1)
        layout.addWidget(version)
        layout.addSpacing(12)
        layout.addWidget(self._login_button)
        layout.addWidget(self._start_button)
        layout.addWidget(self._cancel_button)
        return frame

    def _build_splitter(self) -> QWidget:
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(12)
        splitter.setStyleSheet("QSplitter::handle { background: transparent; }")
        splitter.addWidget(self._build_tree_card())
        splitter.addWidget(self._build_right_column())
        splitter.setStretchFactor(0, 55)
        splitter.setStretchFactor(1, 45)
        splitter.setSizes([700, 580])
        return splitter

    def _build_tree_card(self) -> QWidget:
        card, layout = _make_card("Channels", icon_name="tree")

        search_row = QHBoxLayout()
        search_row.setContentsMargins(20, 0, 20, 12)
        self._search_edit = QLineEdit()
        self._search_edit.setObjectName("searchInput")
        self._search_edit.setPlaceholderText("Search by name or id ...")
        self._search_edit.textChanged.connect(self._on_search_changed)

        expand_btn = _make_flat_button("Expand all")
        collapse_btn = _make_flat_button("Collapse all")
        expand_btn.clicked.connect(lambda: self._tree.expandAll())
        collapse_btn.clicked.connect(lambda: self._tree.collapseAll())

        search_row.addWidget(self._search_edit, 1)
        search_row.addWidget(expand_btn)
        search_row.addWidget(collapse_btn)

        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.setUniformRowHeights(True)
        self._tree.setIndentation(16)
        self._tree.itemExpanded.connect(self._on_item_expanded)
        self._tree.itemChanged.connect(self._on_item_changed)

        hint = QLabel("Check Project, Site or Channel. Tri-state cascades both ways.")
        hint.setObjectName("hintLabel")
        hint.setContentsMargins(20, 0, 20, 16)

        layout.addLayout(search_row)
        layout.addWidget(self._tree, 1)
        layout.addWidget(hint)
        return card

    def _build_right_column(self) -> QWidget:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self._build_options_card())
        layout.addWidget(self._build_log_card(), 1)
        return wrapper

    def _build_options_card(self) -> QWidget:
        card, layout = _make_card("Options", icon_name="sliders")

        form_layout = QVBoxLayout()
        form_layout.setContentsMargins(20, 0, 20, 16)
        form_layout.setSpacing(12)

        self._refresh_check = QCheckBox("Force refresh HTML (ignore cache)")
        self._refresh_check.setChecked(False)

        self._rulebox_check = QCheckBox(
            "Fetch rulebox details (adds Ruleboxes sheet; slower)"
        )
        self._rulebox_check.setChecked(False)
        self._rulebox_check.setToolTip(
            "When off, focus pages for ruleboxes are skipped, so the run "
            "finishes faster and the Ruleboxes sheet is omitted."
        )
        self._rulebox_inter_check = QCheckBox(
            "Also intermediate-stage ruleboxes (may increase processing time)"
        )
        self._rulebox_inter_check.setChecked(False)
        self._rulebox_inter_check.setEnabled(False)

        rulebox_attrs_row = QHBoxLayout()
        rulebox_attrs_row.setSpacing(8)
        self._rulebox_attrs_label = QLabel("Rulebox attrs:")
        self._rulebox_attrs_label.setObjectName("sectionLabel")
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
        out_label = QLabel("Output dir:")
        out_label.setObjectName("sectionLabel")
        self._out_edit = QLineEdit(str(resolve_path(section("paths")["out_dir"])))
        self._out_edit.setObjectName("searchInput")
        browse_btn = _make_secondary_button("Browse ...")
        browse_btn.clicked.connect(self._on_browse_out_dir)
        out_row.addWidget(out_label)
        out_row.addWidget(self._out_edit, 1)
        out_row.addWidget(browse_btn)

        form_layout.addWidget(self._refresh_check)
        form_layout.addWidget(self._rulebox_check)
        form_layout.addWidget(self._rulebox_inter_check)
        form_layout.addLayout(rulebox_attrs_row)
        form_layout.addLayout(out_row)

        layout.addLayout(form_layout)
        return card

    def _build_log_card(self) -> QWidget:
        card, layout = _make_card("Log", icon_name="terminal")

        content_layout = QVBoxLayout()
        content_layout.setContentsMargins(20, 0, 20, 16)

        self._log_view = QPlainTextEdit()
        self._log_view.setObjectName("logTextEdit")
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(5000)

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
        self._progress_bar.setTextVisible(False)

        self._progress_label = QLabel("0/0")
        self._progress_label.setObjectName("progressLabel")

        self._status_value = QLabel("Idle")
        self._status_value.setObjectName("statusValue")
        self._status_value.setProperty("status", "ready")

        layout.addWidget(self._progress_bar, 1)
        layout.addWidget(self._progress_label)
        layout.addWidget(self._status_value)
        return frame

    def _bootstrap(self) -> None:
        try:
            self._credentials = load_credentials()
        except CredentialsError as exc:
            self._log("ERROR", str(exc))
            self._set_status_value("No credentials", "error")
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
            return

        self._log("INFO", f"API base URL:      {self._base_url}")
        self._log("INFO", f"Dataflow base URL: {self._dataflow_base_url}")

        self._session_ok = pu_session.session_exists()
        if self._session_ok:
            self._log("INFO", "pu_auth.json found.")
        else:
            self._log(
                "WARNING",
                "pu_auth.json not found. Click [Login] to authenticate.",
            )
            self._set_status_value("Not logged in", "error")

        self._refresh_login_button()
        self._refresh_start_enabled()
        self._load_projects()

    def _load_projects(self) -> None:
        if self._client is None:
            return
        self._log("INFO", "Loading projects ...")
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

        self._set_status_value("Ready", "ready")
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
        self._log("INFO", f"Loading sites for '{project.name}' ...")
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

        self._refresh_start_enabled()

    def _load_channels(self, site_item: QTreeWidgetItem, site: Site) -> None:
        if self._client is None:
            return
        project = self._project_cache.get(site.project_id)
        if project is None:
            self._log("ERROR", f"Unknown project for site {site.id}, skipping.")
            return

        self._log("INFO", f"Loading channels for '{site.title}' ...")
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

    def _on_api_failed(self, message: str) -> None:
        self._log("ERROR", message)
        self._set_status_value("API error", "error")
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
                return
            self._filter_tree(root, needle)
        finally:
            self._suppress_expand = False

    def _on_search_input(self, _text: str) -> None:
        self._search_timer.start()

    def _flush_search(self) -> None:
        self._on_search_changed(self._search_edit.text())

    def _set_all_visible(self, parent: QTreeWidgetItem) -> None:
        for i in range(parent.childCount()):
            child = parent.child(i)
            child.setHidden(False)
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
            visible = own_match or sub_match
            child.setHidden(not visible)
            if sub_match:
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
        for item in self._iter_channel_items():
            if item.checkState(0) != Qt.Checked:
                continue
            info = item.data(0, Qt.UserRole) or {}
            cid = info.get("id")
            ch = self._channel_cache.get(cid)
            if ch is None:
                continue
            selections.append(ch.to_selection(self._dataflow_base_url))
        return selections

    def _refresh_start_enabled(self) -> None:
        has_creds = self._client is not None
        # Prevent clicking Start during pipeline OR during the background API fetch
        not_running = (self._worker is None) and (not self._fetching_worker)
        logged_in = self._session_ok

        has_selection = bool(self._collect_selections())
        if not has_selection:
            root = self._tree.invisibleRootItem()

            def _has_checked_container(parent):
                for i in range(parent.childCount()):
                    child = parent.child(i)
                    info = child.data(0, Qt.UserRole) or {}
                    if info.get("type") in ("project", "site"):
                        if child.checkState(0) == Qt.Checked:
                            return True
                    if _has_checked_container(child):
                        return True
                return False

            has_selection = _has_checked_container(root)

        enabled = has_creds and has_selection and not_running and logged_in
        self._start_button.setEnabled(enabled)

        if enabled:
            self._start_button.setToolTip("")
        elif not logged_in:
            self._start_button.setToolTip("Please click Login to Productsup first.")
        elif not has_selection:
            self._start_button.setToolTip(
                "Please check at least one channel, site, or project first."
            )
        elif not not_running:
            self._start_button.setToolTip("A pipeline is already running.")
        else:
            self._start_button.setToolTip(
                "API client is not ready; check credentials.json."
            )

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
        )
        self._active_reports_dir = opts.report_dir

        self._start_button.setEnabled(False)
        self._cancel_button.setEnabled(True)
        self._set_status_value("Fetching channels...", "running")

        if unloaded_projects or unloaded_sites:
            self._log("INFO", "Fetching channels for unloaded nodes...")
            self._fetching_worker = True
            fetch_worker = _ApiWorker(
                self._fetch_unloaded_selections,
                selections,
                unloaded_projects,
                unloaded_sites,
            )
            fetch_worker.loaded.connect(
                lambda final_selections: self._begin_pipeline(final_selections, opts)
            )
            fetch_worker.failed.connect(self._on_fetch_channels_failed)
            fetch_worker.finished.connect(
                lambda w=fetch_worker: self._release_worker(w)
            )
            self._api_workers.append(fetch_worker)
            fetch_worker.start()
        else:
            self._begin_pipeline(selections, opts)

    def _fetch_unloaded_selections(
        self, current_sels, unloaded_projects, unloaded_sites
    ) -> list:
        """Helper called in a background thread to fetch missing channels."""
        if self._client is None:
            raise RuntimeError("API client is not initialized.")

        existing_ids = {s.channel_id for s in current_sels}

        for project in unloaded_projects:
            sites = self._client.list_sites(project.id)
            for site in sites:
                channels = self._client.list_channels(site, project)
                for ch in channels:
                    self._channel_cache[ch.id] = ch
                    if ch.id not in existing_ids:
                        current_sels.append(ch.to_selection(self._dataflow_base_url))
                        existing_ids.add(ch.id)

        for site, project in unloaded_sites:
            channels = self._client.list_channels(site, project)
            for ch in channels:
                self._channel_cache[ch.id] = ch
                if ch.id not in existing_ids:
                    current_sels.append(ch.to_selection(self._dataflow_base_url))
                    existing_ids.add(ch.id)

        return current_sels

    def _on_fetch_channels_failed(self, error_msg: str) -> None:
        """Restore UI state if the background API fetch fails."""

        self._fetching_worker = False

        self._log("ERROR", f"Failed to fetch unloaded nodes: {error_msg}")
        self._set_status_value("Fetch failed", "error")
        self._start_button.setEnabled(True)
        self._cancel_button.setEnabled(False)
        _warning(
            self, "Fetch Error", f"Failed to load channels:\n{error_msg}"
        )

    def _begin_pipeline(
        self, selections: list[Selection], opts: PipelineOptions
    ) -> None:
        """Start the actual pipeline after selections are finalized."""
        self._fetching_worker = False

        if not selections:
            self._start_button.setEnabled(True)
            self._cancel_button.setEnabled(False)
            self._set_status_value("Ready", "ready")
            _information(
                self, "No channels", "No channels found to process."
            )
            return

        self._log_view.clear()
        self._progress_bar.setValue(0)
        self._progress_label.setText(f"0/{len(selections)}")
        self._set_status_value("Running", "running")
        self._log(
            "INFO",
            f"Starting pipeline: {len(selections)} channel(s), "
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
        self._worker.stage_changed.connect(self._on_stage)
        self._worker.progress.connect(self._on_progress)
        self._worker.result_ready.connect(self._on_result)
        self._worker.succeeded.connect(self._on_succeeded)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._on_worker_finished)

        self._worker.start()

    # -- login ---------------------------------------------------------

    def _refresh_login_button(self) -> None:
        """Update the login button label and styling."""
        if self._session_ok:
            self._login_button.setText("Login")
            self._login_button.setProperty("flat", True)
            self._login_button.setProperty("secondary", False)
            self._login_button.setToolTip("Your session is active. Click to login again.")
        else:
            self._login_button.setText("Login")
            self._login_button.setProperty("flat", False)
            self._login_button.setProperty("secondary", True)
            self._login_button.setToolTip("")
        style = self._login_button.style()
        style.unpolish(self._login_button)
        style.polish(self._login_button)

    def _on_login_clicked(self) -> None:
        # Clean up any stale worker from a previous run BEFORE creating
        # the new one, so its queued signals cannot reach the handlers
        # and clobber the worker we are about to create.
        if self._login_worker is not None:
            if self._login_worker.isRunning():
                _information(
                    self,
                    "Login in progress",
                    "A login is already in progress.",
                )
                return
            old = self._login_worker
            self._login_worker = None
            self._drop_login_worker(old)
            old.wait(1000)
            old.deleteLater()

        auth_file = pu_session.DEFAULT_AUTH_FILE
        saved_email = ""
        saved_password = ""
        try:
            saved = secret_store.load_saved_login()
        except secret_store.SecretStoreError as exc:
            saved = None
            self._log("WARNING", f"Saved password ignored: {exc}")
        if saved:
            saved_email, saved_password = saved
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
        self._log("INFO", message or f"Login captured: {auth_file}")
        if email:
            self._log("INFO", f"Logged in as {email}")
        self._session_ok = True
        self._refresh_login_button()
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

        lines = ["Login successful."]
        if email:
            lines.append(f"Logged in as {email}.")
        if cookies:
            lines.append(f"Saved {len(cookies)} session cookie(s) to {auth_file}.")
        if message:
            lines.append(message)
        if remember_note:
            lines.append(remember_note)
        summary = "\n".join(lines)
        QTimer.singleShot(
            0,
            lambda: _information(self, "Login successful", summary),
        )

    def _on_login_failed(self, message: str) -> None:
        # Do NOT clear self._login_worker here; see _on_login_finished.
        self._log("ERROR", f"Login failed: {message}")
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

        _warning(self, "Login failed", message)

    def _on_cancel_clicked(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self._cancel_button.setEnabled(False)
            self._set_status_value("Cancelling ...", "running")
            self._log("INFO", "Cancel requested.")

    def _on_stage(self, stage: str) -> None:
        labels = {
            STAGE_FETCHING: "Fetching HTML",
            STAGE_PARSING: "Parsing HTML",
            STAGE_WRITING: "Writing report",
            STAGE_DONE: "Done",
        }
        self._log("INFO", f"Stage: {stage}")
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
        self._progress_label.setText(f"{done}/{total}")
        self._log(
            "INFO",
            f"[{status}] {selection.channel_name} " f"(id={selection.channel_id})",
        )

    def _on_result(self, result) -> None:
        sel = result.selection
        if result.error:
            self._log(
                "ERROR",
                f"{sel.channel_name} ({sel.channel_id}): " f"{result.error}",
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
        failed = len(results) - succeeded
        self._log(
            "INFO",
            f"Pipeline done: {succeeded} succeeded / {failed} failed.",
        )

        reports_dir = (
            self._active_reports_dir
            if self._active_reports_dir is not None
            else Path(
                self._out_edit.text().strip()
                or resolve_path(section("paths")["out_dir"])
            )
            / "reports"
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

        self._set_status_value(f"Done ({succeeded}/{len(results)})", "done")

        auth_failures = [
            r
            for r in results
            if r.error
            and ("403" in r.error or "401" in r.error or "unauthor" in r.error.lower())
        ]
        if auth_failures:
            answer = _question(
                self,
                "Session may have expired",
                f"{len(auth_failures)} channel(s) failed with a "
                f"403/401 error.\n\n"
                f"The Productsup session may have expired.\n\n"
                f"Login again now?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                self._session_ok = False
                self._refresh_login_button()
                self._refresh_start_enabled()
                self._on_login_clicked()
                return

        if report_paths:
            root_note = ""
            if root_reports:
                root_note = (
                    "\n\n(Channel reports are in project subfolders; "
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
            _information(self, "Reports ready", msg)
        elif failed > 0:
            _warning(
                self,
                "All channels failed",
                f"All {failed} channel(s) failed.\n"
                f"See {ERRORS_FILENAME} in:\n{reports_dir}",
            )

    def _on_failed(self, message: str) -> None:
        self._log("ERROR", message)
        self._set_status_value("Failed", "error")
        _warning(self, "Pipeline failed", message)

    def _on_worker_finished(self) -> None:
        self._cancel_button.setEnabled(False)
        self._worker = None
        self._active_reports_dir = None
        self._refresh_start_enabled()

    def _log(self, level: str, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_view.appendPlainText(f"[{ts}] [{level}] {redact_token(message)}")

    def _set_status_value(self, text: str, status: str) -> None:
        self._status_value.setText(text)
        if self._status_value.property("status") != status:
            self._status_value.setProperty("status", status)
            style = self._status_value.style()
            style.unpolish(self._status_value)
            style.polish(self._status_value)

    def closeEvent(self, event) -> None:  # noqa: N802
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


def _load_stylesheet(app: QApplication) -> None:
    style_file = resolve_path(section("paths")["style_file"])
    if style_file.exists():
        try:
            with style_file.open("r", encoding="utf-8") as handle:
                app.setStyleSheet(handle.read())
        except OSError:
            pass


def run(opts: PipelineOptions | None = None) -> int:
    _set_windows_app_user_model_id()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setApplicationDisplayName(APP_TITLE)
    try:
        app.setDesktopFileName(APP_TITLE)
    except AttributeError:
        pass
    icon = _app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    _load_stylesheet(app)
    window = AttrMapGetterWindow(opts)
    window.show()
    return app.exec()
