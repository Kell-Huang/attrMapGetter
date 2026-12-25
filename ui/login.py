"""Login worker thread and the modal two-step login dialog."""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPropertyAnimation,
    Qt,
    QThread,
    Signal,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core import login as pu_login
from core import secret_store

from .theme import _app_icon, _login_animations_enabled, _set_tracking
from .widgets import _LoginBrandPanel


class LoginWorker(QThread):
    """Drive core.login.LoginFlow off the GUI thread."""

    step_required = Signal(object)  # LoginStep
    finished_ok = Signal(object)  # dict: auth_file / message / cookies / email
    failed = Signal(str)

    def __init__(
        self,
        auth_file: Path,
        parent: QObject | None = None,
        *,
        url: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_file = auth_file
        self._url = (url or "").strip() or pu_login.DEFAULT_URL
        self._email = ""
        self._password: str | None = None
        self._answer: tuple[str, ...] | None = None
        self._answer_ready = threading.Event()
        self._cancelled = threading.Event()

    @property
    def email(self) -> str:
        return self._email

    @property
    def url(self) -> str:
        """Login start/verification page (defaults to login_default_url)."""
        return self._url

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
            url=self._url,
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
    current step and reports errors. Enter submits the active step from any
    field (and from the verification-method picker); Escape cancels.
    """

    _STEP_COPY = {
        "login": (
            1,
            "Credentials",
            "Sign in with your Productsup email and password.",
            "SIGN IN",
            "Login to Productsup",
            "Enter your Productsup email and password.",
        ),
        "otp": (
            2,
            "Verification",
            "Confirm it is you with a code from your authenticator app.",
            "TWO-FACTOR CHECK",
            "Two-factor authentication",
            "Enter the code from your authenticator app.",
        ),
        "password_reset": (
            2,
            "New password",
            "The platform needs a fresh password before continuing.",
            "PASSWORD UPDATE",
            "Reset password",
            "The platform requires you to set a new password before "
            "continuing. Enter the new password twice.",
        ),
        "select": (
            2,
            "Verify method",
            "Pick how you want to prove your identity.",
            "VERIFICATION METHOD",
            "Choose verification method",
            "Select how you want to verify your account.",
        ),
    }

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
        self._panel_anim: QPropertyAnimation | None = None
        self._fade_played = False
        self._validated_fields: list[QLineEdit] = []
        self._worker.step_required.connect(self.show_step)
        self.setObjectName("loginDialog")
        self.setWindowTitle("Login to Productsup")
        self.setWindowIcon(_app_icon())
        self.setModal(True)
        self.setMinimumWidth(640)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.setSizeConstraint(QLayout.SetFixedSize)

        self._brand = _LoginBrandPanel(self)
        root.addWidget(self._brand)

        content = QWidget(self)
        content.setObjectName("loginContent")
        content.setAttribute(Qt.WA_StyledBackground, True)
        content.setFixedWidth(436)
        root.addWidget(content)

        col = QVBoxLayout(content)
        col.setContentsMargins(32, 26, 32, 24)
        col.setSpacing(0)

        self._eyebrow = QLabel("SIGN IN", content)
        self._eyebrow.setObjectName("loginEyebrow")
        _set_tracking(self._eyebrow, 1.8)
        col.addWidget(self._eyebrow)
        col.addSpacing(8)

        self._heading = QLabel("Login to Productsup", content)
        self._heading.setObjectName("loginHeading")
        self._heading.setWordWrap(True)
        col.addWidget(self._heading)
        col.addSpacing(6)

        self._hint = QLabel("Enter your Productsup email and password.", content)
        self._hint.setObjectName("loginHint")
        self._hint.setWordWrap(True)
        col.addWidget(self._hint)
        col.addSpacing(20)

        self._stack = QStackedWidget(content)
        self._stack.setObjectName("loginStack")
        col.addWidget(self._stack)

        # -- email + password panel -------------------------------------
        self._login_panel = QWidget()
        self._login_panel.setObjectName("loginPanel")
        login_layout = QVBoxLayout(self._login_panel)
        login_layout.setContentsMargins(0, 0, 0, 0)
        login_layout.setSpacing(0)

        self._email_edit = QLineEdit(initial_email)
        self._email_edit.setObjectName("loginEmailEdit")
        self._email_edit.setPlaceholderText("name@company.com")
        self._email_edit.setAccessibleName("Email")
        self._password_edit = QLineEdit()
        self._password_edit.setObjectName("loginPasswordEdit")
        self._password_edit.setEchoMode(QLineEdit.Password)
        self._password_edit.setPlaceholderText("Password")
        self._password_edit.setAccessibleName("Password")
        if initial_password:
            self._password_edit.setText(initial_password)

        self._show_password = QCheckBox("Show password")
        self._show_password.setObjectName("loginShowPassword")
        self._show_password.toggled.connect(self._on_show_password)
        self._remember_password_check = QCheckBox(
            "Remember password on this computer"
        )
        self._remember_password_check.setObjectName("loginRememberPassword")
        self._remember_password_check.setToolTip(
            "Encrypted with Windows DPAPI; only your Windows user account "
            "on this machine can decrypt it."
        )
        self._remember_password_check.setChecked(secret_store.is_supported())
        self._remember_password_check.setVisible(secret_store.is_supported())

        login_layout.addWidget(self._make_field("EMAIL", self._email_edit))
        login_layout.addSpacing(12)
        login_layout.addWidget(self._make_field("PASSWORD", self._password_edit))
        login_layout.addSpacing(10)
        login_layout.addWidget(self._show_password)
        login_layout.addSpacing(8)
        login_layout.addWidget(self._remember_password_check)
        login_layout.addStretch(1)
        self._stack.addWidget(self._login_panel)

        # -- authenticator code panel -----------------------------------
        self._otp_panel = QWidget()
        self._otp_panel.setObjectName("loginPanel")
        otp_layout = QVBoxLayout(self._otp_panel)
        otp_layout.setContentsMargins(0, 0, 0, 0)
        otp_layout.setSpacing(0)
        self._otp_edit = QLineEdit()
        self._otp_edit.setObjectName("loginOtpEdit")
        self._otp_edit.setPlaceholderText("000 000")
        self._otp_edit.setMaxLength(12)
        self._otp_edit.setAccessibleName("Authenticator code")
        self._otp_edit.setAlignment(Qt.AlignCenter)
        _set_tracking(self._otp_edit, 1.5)
        otp_layout.addWidget(
            self._make_field("AUTHENTICATOR CODE", self._otp_edit)
        )
        otp_layout.addSpacing(8)
        otp_note = QLabel("6-digit code from your authenticator app · spaces are ignored", self._otp_panel)
        otp_note.setObjectName("loginFieldNote")
        otp_note.setWordWrap(True)
        _set_tracking(otp_note, 0.4)
        otp_layout.addWidget(otp_note)
        otp_layout.addStretch(1)
        self._stack.addWidget(self._otp_panel)

        # -- forced password reset panel --------------------------------
        self._reset_panel = QWidget()
        self._reset_panel.setObjectName("loginPanel")
        reset_layout = QVBoxLayout(self._reset_panel)
        reset_layout.setContentsMargins(0, 0, 0, 0)
        reset_layout.setSpacing(0)
        self._new_password_edit = QLineEdit()
        self._new_password_edit.setObjectName("loginNewPasswordEdit")
        self._new_password_edit.setEchoMode(QLineEdit.Password)
        self._new_password_edit.setPlaceholderText("New password")
        self._new_password_edit.setAccessibleName("New password")
        self._confirm_password_edit = QLineEdit()
        self._confirm_password_edit.setObjectName("loginConfirmPasswordEdit")
        self._confirm_password_edit.setEchoMode(QLineEdit.Password)
        self._confirm_password_edit.setPlaceholderText("Confirm new password")
        self._confirm_password_edit.setAccessibleName("Confirm new password")
        self._show_reset_password = QCheckBox("Show new password")
        self._show_reset_password.setObjectName("loginShowResetPassword")
        self._show_reset_password.toggled.connect(self._on_show_reset_password)
        reset_layout.addWidget(
            self._make_field("NEW PASSWORD", self._new_password_edit)
        )
        reset_layout.addSpacing(12)
        reset_layout.addWidget(
            self._make_field("CONFIRM PASSWORD", self._confirm_password_edit)
        )
        reset_layout.addSpacing(10)
        reset_layout.addWidget(self._show_reset_password)
        reset_layout.addStretch(1)
        self._stack.addWidget(self._reset_panel)

        # -- verification method chooser --------------------------------
        self._select_panel = QWidget()
        self._select_panel.setObjectName("loginPanel")
        select_layout = QVBoxLayout(self._select_panel)
        select_layout.setContentsMargins(0, 0, 0, 0)
        select_layout.setSpacing(0)
        self._select_combo = QComboBox()
        self._select_combo.setObjectName("loginSelectCombo")
        self._select_combo.setAccessibleName("Verification method")
        select_layout.addWidget(
            self._make_field("VERIFICATION METHOD", self._select_combo)
        )
        select_layout.addStretch(1)
        self._stack.addWidget(self._select_panel)

        # -- feedback + actions -----------------------------------------
        col.addSpacing(14)
        self._error_label = QLabel("", content)
        self._error_label.setObjectName("loginError")
        self._error_label.setWordWrap(True)
        col.addWidget(self._error_label)

        self._status_label = QLabel("", content)
        self._status_label.setObjectName("loginStatus")
        self._status_label.setWordWrap(True)
        col.addWidget(self._status_label)

        col.addSpacing(16)
        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(10)
        button_row.addStretch(1)
        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("loginCancel")
        self._cancel_btn.setMinimumWidth(94)
        self._cancel_btn.setAutoDefault(False)
        self._cancel_btn.setDefault(False)
        self._cancel_btn.clicked.connect(self.reject)
        self._primary_btn = QPushButton("Login")
        self._primary_btn.setObjectName("loginPrimary")
        self._primary_btn.setMinimumWidth(108)
        self._primary_btn.setAutoDefault(False)
        self._primary_btn.setDefault(False)
        self._primary_btn.clicked.connect(self._on_primary)
        button_row.addWidget(self._cancel_btn)
        button_row.addWidget(self._primary_btn)
        col.addLayout(button_row)

        self._show_panel("login")
        self._apply_step_copy("login")
        self._status_label.setVisible(False)
        self._error_label.setVisible(False)

        if initial_email:
            self._password_edit.setFocus()
        else:
            self._email_edit.setFocus()

    # -- layout helpers -------------------------------------------------

    def _make_field(self, label_text: str, editor: QWidget) -> QWidget:
        """Label-above-field group used by every step."""
        box = QWidget(self)
        box.setObjectName("loginField")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        label = QLabel(label_text, box)
        label.setProperty("fieldLabel", True)
        label.setBuddy(editor)
        _set_tracking(label, 1.0)
        layout.addWidget(label)
        layout.addWidget(editor)
        if isinstance(editor, QLineEdit):
            self._validated_fields.append(editor)
            editor.textChanged.connect(self._clear_invalid)
        return box

    def _apply_step_copy(self, mode: str) -> None:
        step_no, title, caption, eyebrow, heading, hint = self._STEP_COPY[mode]
        self._brand.set_step(step_no, title, caption)
        self._eyebrow.setText(eyebrow)
        self._heading.setText(heading)
        self._hint.setText(hint)

    def _play_panel_transition(self, widget: QWidget) -> None:
        """Fade the incoming step in; skipped when OS animations are off."""
        if not _login_animations_enabled():
            return
        if self._panel_anim is not None:
            try:
                self._panel_anim.stop()
            except RuntimeError:
                pass
            self._panel_anim = None
        for page in (
            self._login_panel,
            self._otp_panel,
            self._reset_panel,
            self._select_panel,
        ):
            if page.graphicsEffect() is not None:
                page.setGraphicsEffect(None)
        effect = QGraphicsOpacityEffect(widget)
        effect.setOpacity(0.0)
        widget.setGraphicsEffect(effect)
        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setDuration(220)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def _finish() -> None:
            if widget.graphicsEffect() is effect:
                widget.setGraphicsEffect(None)

        anim.finished.connect(_finish)
        self._panel_anim = anim
        anim.start(QPropertyAnimation.DeleteWhenStopped)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._fade_played:
            return
        self._fade_played = True
        if not _login_animations_enabled():
            return
        self.setWindowOpacity(0.0)
        anim = QPropertyAnimation(self, b"windowOpacity", self)
        anim.setDuration(180)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.start(QPropertyAnimation.DeleteWhenStopped)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        """Enter submits the current step from any field or picker."""
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if self._cancel_btn.hasFocus():
                self.reject()
            elif self._primary_btn.isEnabled():
                self._on_primary()
            event.accept()
            return
        super().keyPressEvent(event)

    # -- worker -> dialog ----------------------------------------------

    def _clear_invalid(self, *_args) -> None:
        for field in self._validated_fields:
            if field.property("invalid"):
                field.setProperty("invalid", False)
                style = field.style()
                style.unpolish(field)
                style.polish(field)

    def _mark_invalid(self, field: QLineEdit | None) -> None:
        for edit in self._validated_fields:
            wanted = field is not None and edit is field
            if bool(edit.property("invalid")) != wanted:
                edit.setProperty("invalid", wanted)
                style = edit.style()
                style.unpolish(edit)
                style.polish(edit)

    def _step_error_field(self, step: pu_login.LoginStep) -> QLineEdit | None:
        if not step.error:
            return None
        if step.kind == "username":
            return self._email_edit
        if step.kind == "password":
            return self._password_edit
        if step.kind == "otp":
            return self._otp_edit
        if step.kind == "password_reset":
            return self._new_password_edit
        return None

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

        if step.kind in ("username", "password"):
            self._show_panel("login")
            self._apply_step_copy("login")
            self._primary_btn.setText("Login")
            if not self._email_edit.text().strip() and self._worker.email:
                self._email_edit.setText(self._worker.email)
            self._password_edit.clear()
            if (
                step.kind != "username"
                and self._email_edit.text().strip()
            ):
                self._password_edit.setFocus()
            else:
                self._email_edit.setFocus()
        elif step.kind == "otp":
            self._show_panel("otp")
            self._apply_step_copy("otp")
            self._primary_btn.setText("Verify")
            self._otp_edit.clear()
            self._otp_edit.setFocus()
        elif step.kind == "password_reset":
            self._show_panel("password_reset")
            self._apply_step_copy("password_reset")
            self._primary_btn.setText("Save password")
            self._new_password_edit.clear()
            self._confirm_password_edit.clear()
            self._new_password_edit.setFocus()
        elif step.kind == "select":
            self._show_panel("select")
            self._apply_step_copy("select")
            self._primary_btn.setText("Continue")
            self._select_combo.clear()
            self._select_combo.addItems(list(step.options))
            self._select_combo.setFocus()

        self._set_error(step.error, self._step_error_field(step))

    # -- UI events ------------------------------------------------------

    def _show_panel(self, mode: str) -> None:
        previous = self._mode
        self._mode = mode
        target = {
            "login": self._login_panel,
            "otp": self._otp_panel,
            "password_reset": self._reset_panel,
            "select": self._select_panel,
        }[mode]
        self._stack.setCurrentWidget(target)
        if mode != previous and self.isVisible():
            self._play_panel_transition(target)

    def _on_show_password(self, checked: bool) -> None:
        self._password_edit.setEchoMode(
            QLineEdit.Normal if checked else QLineEdit.Password
        )

    def _on_show_reset_password(self, checked: bool) -> None:
        mode = QLineEdit.Normal if checked else QLineEdit.Password
        self._new_password_edit.setEchoMode(mode)
        self._confirm_password_edit.setEchoMode(mode)

    def _set_error(self, message: str, field: QLineEdit | None = None) -> None:
        if field is not None:
            self._mark_invalid(field)
        else:
            self._clear_invalid()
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
                self._set_error("Please enter your email.", self._email_edit)
                self._email_edit.setFocus()
                return
            if not password:
                self._set_error("Please enter your password.", self._password_edit)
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
            code = "".join(self._otp_edit.text().split())
            if not code:
                self._set_error(
                    "Please enter the authenticator code.", self._otp_edit
                )
                self._otp_edit.setFocus()
                return
            self._set_busy(True, "Verifying code ...")
            self._worker.submit_value(code)
        elif self._mode == "password_reset":
            new_password = self._new_password_edit.text()
            confirm = self._confirm_password_edit.text()
            if not new_password:
                self._set_error(
                    "Please enter a new password.", self._new_password_edit
                )
                self._new_password_edit.setFocus()
                return
            if new_password != confirm:
                self._set_error(
                    "The two passwords do not match.",
                    self._confirm_password_edit,
                )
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
