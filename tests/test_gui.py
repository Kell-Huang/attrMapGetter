from __future__ import annotations

import os
import tempfile
import threading
import unittest
import warnings
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox

    from ui import gui, main_window

    HAS_GUI = True
except Exception:  # noqa: BLE001
    HAS_GUI = False

from core.models import ChannelResult, PipelineOptions


@unittest.skipUnless(HAS_GUI, "PySide6 / offscreen GUI not available")
class GuiOptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        gui._load_stylesheet(cls.app)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_gui_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        # Keep tests offline: do not load real credentials or start API threads.
        bootstrap = mock.patch.object(gui.AttrMapGetterWindow, "_bootstrap")
        bootstrap.start()
        self.addCleanup(bootstrap.stop)

    def _window(self, opts: PipelineOptions | None = None):
        window = gui.AttrMapGetterWindow(opts)
        self.addCleanup(window.close)
        self.addCleanup(window.deleteLater)
        return window

    def test_start_button_uses_primary_style(self) -> None:
        window = self._window()
        self.assertTrue(window._start_button.property("primary"))
        style = (Path(__file__).resolve().parent.parent / "style.qss").read_text(
            encoding="utf-8"
        )
        self.assertIn('QPushButton[primary="true"]', style)

    def test_defaults_have_rulebox_switch_off_and_children_disabled(self) -> None:
        window = self._window()
        self.assertFalse(window._rulebox_check.isChecked())
        self.assertFalse(window._rulebox_inter_check.isChecked())
        self.assertFalse(window._rulebox_inter_check.isEnabled())
        self.assertFalse(window._rulebox_attrs_edit.isEnabled())
        self.assertFalse(window._rulebox_attr_match_combo.isEnabled())
        self.assertFalse(window._rulebox_attrs_label.isEnabled())
        self.assertEqual(
            window._rulebox_attr_match_combo.currentData(), "exact"
        )
        self.assertFalse(window._refresh_check.isChecked())
        self.assertTrue(window._group_site_check.isChecked())

    def test_initial_options_are_applied(self) -> None:
        out_dir = self.tmp / "custom_out"
        opts = PipelineOptions(
            out_dir=out_dir,
            refresh=True,
            rulebox_stages=("export", "intermediate"),
            rulebox_attrs=("a", "b"),
            rulebox_attr_match="broad",
        )
        window = self._window(opts)
        self.assertTrue(window._refresh_check.isChecked())
        self.assertTrue(window._rulebox_check.isChecked())
        self.assertTrue(window._rulebox_inter_check.isChecked())
        self.assertTrue(window._rulebox_inter_check.isEnabled())
        self.assertTrue(window._rulebox_attrs_edit.isEnabled())
        self.assertTrue(window._rulebox_attr_match_combo.isEnabled())
        self.assertEqual(
            window._rulebox_attr_match_combo.currentData(), "broad"
        )
        self.assertEqual(window._rulebox_attrs_edit.text(), "a, b")
        self.assertEqual(window._out_edit.text(), str(out_dir))

    def test_initial_export_only_enables_children_not_intermediate(self) -> None:
        window = self._window(PipelineOptions(rulebox_stages=("export",)))
        self.assertTrue(window._rulebox_check.isChecked())
        self.assertFalse(window._rulebox_inter_check.isChecked())
        self.assertTrue(window._rulebox_inter_check.isEnabled())
        self.assertTrue(window._rulebox_attrs_edit.isEnabled())

    def test_master_toggle_enables_and_clears_children(self) -> None:
        window = self._window()
        window._rulebox_check.setChecked(True)
        self.app.processEvents()
        self.assertTrue(window._rulebox_inter_check.isEnabled())
        self.assertTrue(window._rulebox_attrs_edit.isEnabled())
        self.assertTrue(window._rulebox_attr_match_combo.isEnabled())

        with mock.patch.object(
            main_window, "_question", return_value=gui.QMessageBox.Yes
        ):
            window._rulebox_inter_check.setChecked(True)
            self.app.processEvents()
        self.assertTrue(window._rulebox_check.isChecked())
        self.assertTrue(window._rulebox_inter_check.isChecked())

        window._rulebox_check.setChecked(False)
        self.app.processEvents()
        self.assertFalse(window._rulebox_inter_check.isChecked())
        self.assertFalse(window._rulebox_inter_check.isEnabled())
        self.assertFalse(window._rulebox_attrs_edit.isEnabled())
        self.assertFalse(window._rulebox_attr_match_combo.isEnabled())

    def test_declining_intermediate_restores_master_switch(self) -> None:
        window = self._window()
        with mock.patch.object(
            main_window, "_question", return_value=gui.QMessageBox.No
        ):
            window._rulebox_inter_check.setChecked(True)
            self.app.processEvents()
        self.assertFalse(window._rulebox_check.isChecked())
        self.assertFalse(window._rulebox_inter_check.isChecked())
        self.assertFalse(window._rulebox_inter_check.isEnabled())
        self.assertFalse(window._rulebox_attrs_edit.isEnabled())
        self.assertFalse(window._rulebox_attr_match_combo.isEnabled())

    def test_start_collects_rulebox_stages_from_checkboxes(self) -> None:
        from tests import make_selection

        window = self._window()
        captured: list[PipelineOptions] = []
        window._collect_selections = lambda: [make_selection("500")]  # type: ignore[method-assign]
        window._begin_pipeline = lambda selections, opts: captured.append(opts)  # type: ignore[method-assign]

        with mock.patch.object(
            main_window, "_question", return_value=gui.QMessageBox.Yes
        ):
            window._rulebox_check.setChecked(True)
            self.app.processEvents()
            window._rulebox_inter_check.setChecked(True)
            self.app.processEvents()
        window._out_edit.setText(str(self.tmp))
        window._rulebox_attrs_edit.setText("attr_a, attr_b")
        window._rulebox_attr_match_combo.setCurrentIndex(
            window._rulebox_attr_match_combo.findData("broad")
        )
        window._on_start_clicked()

        self.assertEqual(len(captured), 1)
        opts = captured[0]
        self.assertEqual(opts.rulebox_stages, ("export", "intermediate"))
        self.assertEqual(opts.rulebox_attrs, ("attr_a", "attr_b"))
        self.assertEqual(opts.rulebox_attr_match, "broad")
        self.assertEqual(opts.out_dir, self.tmp)
        self.assertTrue(opts.group_by_site)

    def test_group_by_site_checkbox_passed_to_options(self) -> None:
        from tests import make_selection

        window = self._window()
        captured: list[PipelineOptions] = []
        window._collect_selections = lambda: [make_selection("500")]  # type: ignore[method-assign]
        window._begin_pipeline = lambda selections, opts: captured.append(opts)  # type: ignore[method-assign]
        window._out_edit.setText(str(self.tmp))
        window._group_site_check.setChecked(False)
        window._on_start_clicked()

        self.assertEqual(len(captured), 1)
        self.assertFalse(captured[0].group_by_site)
        self.assertIs(window._active_group_by_site, False)

    def test_initial_group_by_site_false_is_applied(self) -> None:
        window = self._window(PipelineOptions(group_by_site=False))
        self.assertFalse(window._group_site_check.isChecked())

    def test_writing_progress_updates_status_bar_and_label(self) -> None:
        from tests import make_selection

        window = self._window()
        window._on_progress(
            2, 5, make_selection("500", channel_name="Feed X"), "written"
        )
        self.assertEqual(window._progress_bar.value(), 40)
        self.assertEqual(window._progress_label.text(), "2/5")
        self.assertEqual(window._status_value.text(), "Writing 2/5")
        self.assertIn("[written]", window._log_view.toPlainText())

    def test_cancel_while_fetching_unloaded_channels_sets_event(self) -> None:
        window = self._window()
        cancel_event = threading.Event()
        window._fetching_worker = True
        window._fetch_cancel_event = cancel_event
        window._cancel_button.setEnabled(True)
        window._on_cancel_clicked()
        self.assertTrue(cancel_event.is_set())
        self.assertFalse(window._cancel_button.isEnabled())
        self.assertIn("Cancel requested", window._log_view.toPlainText())

    def test_fetch_unloaded_selections_checks_cancel_event(self) -> None:
        window = self._window()
        window._client = mock.MagicMock()
        cancel_event = threading.Event()
        cancel_event.set()
        with self.assertRaises(main_window._FetchCancelled):
            window._fetch_unloaded_selections([], [], [], cancel_event)
        window._client.list_sites.assert_not_called()

    def test_cancelled_fetch_loaded_does_not_start_pipeline(self) -> None:
        window = self._window()
        started: list[tuple] = []
        window._begin_pipeline = lambda selections, opts: started.append(
            (selections, opts)
        )
        cancel_event = threading.Event()
        cancel_event.set()
        window._fetching_worker = True
        window._fetch_cancel_event = cancel_event
        window._on_fetch_channels_loaded([], PipelineOptions(out_dir=self.tmp))
        self.assertEqual(started, [])
        self.assertFalse(window._fetching_worker)
        self.assertEqual(window._status_value.text(), "Cancelled")
        self.assertIsNone(window._fetch_cancel_event)

    def test_succeeded_with_cancelled_channels_reports_cancelled(self) -> None:
        from tests import make_selection

        window = self._window()
        ok = ChannelResult(
            selection=make_selection("500", channel_name="Feed OK"),
            rows=[["Imp", "R", "Inter", "Main Source"]],
            has_export=False,
        )
        cancelled = ChannelResult(
            selection=make_selection("501", channel_name="Feed Skip"),
            error="ERROR: cancelled",
        )
        calls: list[tuple[str, str]] = []
        with mock.patch.object(
            main_window,
            "_information",
            side_effect=lambda parent, title, msg: calls.append((title, msg)),
        ):
            window._on_succeeded([ok, cancelled], [self.tmp / "report.xlsx"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "Cancelled")
        self.assertIn("1 channel(s) cancelled", calls[0][1])
        self.assertNotIn("failed", calls[0][1].lower())
        self.assertIn("cancelled", window._status_value.text())

        calls.clear()
        with mock.patch.object(
            main_window,
            "_information",
            side_effect=lambda parent, title, msg: calls.append((title, msg)),
        ), mock.patch.object(main_window, "_warning") as warning:
            window._on_succeeded([cancelled], [])
        self.assertEqual(calls[0][0], "Cancelled")
        self.assertIn("Run cancelled", calls[0][1])
        warning.assert_not_called()
        self.assertEqual(window._status_value.text(), "Cancelled")

    def test_rulebox_progress_updates_bar_status_and_log(self) -> None:
        window = self._window()
        window._on_rulebox_progress(
            3,
            60,
            120,
            1200,
            "[INFO] rulebox: 3 feed(s), 1200 export page(s) to fetch",
        )
        self.assertEqual(window._progress_bar.value(), 10)
        self.assertIn("3/60", window._progress_label.text())
        self.assertIn("120/1200", window._progress_label.text())
        self.assertEqual(window._status_value.text(), "Rulebox 120/1200")
        log_text = window._log_view.toPlainText()
        self.assertIn("1200 export page", log_text)
        window._on_rulebox_progress(
            4, 60, 130, 1200, "[WARN] rulebox export/Attr: HTTP 500"
        )
        log_text = window._log_view.toPlainText()
        self.assertIn("[WARNING]", log_text)
        self.assertIn("HTTP 500", log_text)

    def test_pipeline_truncation_warning_reaches_log_panel(self) -> None:
        window = self._window()
        window._on_pipeline_warning(
            "[WARN] Report Feed X (500): 2 cell(s) truncated at Excel's "
            "32,767-char limit (max 40,000 chars omitted at Intermediate / Inter)"
        )
        log_text = window._log_view.toPlainText()
        self.assertIn("[WARNING]", log_text)
        self.assertIn("Feed X (500): 2 cell(s) truncated", log_text)
        self.assertNotIn("[WARN]", log_text)

        worker = gui.PipelineWorker([], PipelineOptions(out_dir=self.tmp))
        self.addCleanup(worker.deleteLater)
        seen: list[str] = []
        worker.warning.connect(seen.append)
        worker._emit_warning("[WARN] Report truncation summary: test")
        self.assertEqual(seen, ["[WARN] Report truncation summary: test"])

    def test_drop_login_worker_suppresses_unconnected_disconnect_warnings(self) -> None:
        worker = gui.LoginWorker(self.tmp / "auth.json")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            gui.AttrMapGetterWindow._drop_login_worker(worker)
        self.assertEqual(caught, [])

    def test_password_reset_step_shows_reset_panel_and_validates_confirmation(self) -> None:
        worker = gui.LoginWorker(self.tmp / "auth.json")
        self.addCleanup(worker.deleteLater)
        dialog = gui.LoginDialog(worker)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.reject)

        step = gui.pu_login.LoginStep(
            kind="password_reset", error="Password must be at least 12 characters."
        )
        dialog.show_step(step)
        self.assertEqual(dialog._mode, "password_reset")
        self.assertFalse(dialog._reset_panel.isHidden())
        self.assertTrue(dialog._login_panel.isHidden())
        self.assertEqual(dialog._primary_btn.text(), "Save password")
        self.assertEqual(
            dialog._error_label.text(), "Password must be at least 12 characters."
        )

        dialog._new_password_edit.setText("NewPass123!")
        dialog._confirm_password_edit.setText("Different")
        dialog._on_primary()
        self.assertEqual(dialog._error_label.text(), "The two passwords do not match.")
        self.assertIsNone(worker._answer)

        dialog._confirm_password_edit.setText("NewPass123!")
        dialog._on_primary()
        self.assertEqual(worker._answer, ("value", "NewPass123!"))
        self.assertEqual(dialog._effective_password, "NewPass123!")

        with mock.patch.object(
            gui.secret_store, "is_supported", return_value=True
        ), mock.patch.object(gui.secret_store, "save_saved_login") as save:
            dialog._remember_password_check.setChecked(True)
            ok, _note = dialog.persist_credentials("me@example.com")
        self.assertTrue(ok)
        save.assert_called_once_with("me@example.com", "NewPass123!")

    def _login_dialog(self, **kwargs):
        worker = mock.MagicMock()
        worker.email = ""
        dialog = gui.LoginDialog(worker, **kwargs)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.reject)
        dialog.show()
        self.addCleanup(dialog.hide)
        self.app.processEvents()
        return worker, dialog

    def test_enter_key_submits_every_login_step_once(self) -> None:
        worker, dialog = self._login_dialog()

        # Credentials: Enter in the password field starts the worker once.
        dialog._email_edit.setText("me@example.com")
        dialog._password_edit.setText("secret")
        dialog._password_edit.setFocus()
        QTest.keyClick(dialog._password_edit, Qt.Key_Return)
        self.app.processEvents()
        worker.set_credentials.assert_called_once_with(
            "me@example.com", "secret"
        )
        worker.start.assert_called_once_with()
        worker.submit_login.assert_not_called()

        # OTP: Enter submits even though the dialog is already busy afterwards.
        dialog.show_step(gui.pu_login.LoginStep(kind="otp"))
        dialog._otp_edit.setText("482 913")
        dialog._otp_edit.setFocus()
        QTest.keyClick(dialog._otp_edit, Qt.Key_Return)
        QTest.keyClick(dialog._otp_edit, Qt.Key_Return)
        self.app.processEvents()
        worker.submit_value.assert_called_once_with("482913")

        # Forced reset: Enter from the confirmation field saves the password.
        worker.submit_value.reset_mock()
        dialog.show_step(gui.pu_login.LoginStep(kind="password_reset"))
        dialog._new_password_edit.setText("NewPass123!")
        dialog._confirm_password_edit.setText("NewPass123!")
        dialog._confirm_password_edit.setFocus()
        QTest.keyClick(dialog._confirm_password_edit, Qt.Key_Return)
        self.app.processEvents()
        worker.submit_value.assert_called_once_with("NewPass123!")

        # Method picker: Enter on the combo box continues.
        worker.submit_value.reset_mock()
        dialog.show_step(
            gui.pu_login.LoginStep(
                kind="select", options=("Authenticator application", "Email")
            )
        )
        dialog._select_combo.setFocus()
        QTest.keyClick(dialog._select_combo, Qt.Key_Return)
        self.app.processEvents()
        worker.submit_value.assert_called_once_with("1")

        # Rejected credentials: Enter submits the retyped password once.
        dialog.show_step(
            gui.pu_login.LoginStep(
                kind="password", error="Invalid username or password."
            )
        )
        dialog._email_edit.setText("me@example.com")
        dialog._password_edit.setText("correct-horse")
        dialog._password_edit.setFocus()
        QTest.keyClick(dialog._password_edit, Qt.Key_Return)
        self.app.processEvents()
        worker.submit_login.assert_called_once_with(
            "me@example.com", "correct-horse"
        )

    def test_typing_letters_never_submits_or_clears_credentials(self) -> None:
        worker, dialog = self._login_dialog()
        dialog._email_edit.clear()
        dialog._email_edit.setFocus()
        QTest.keyClicks(dialog._email_edit, "me@example.com")
        dialog._password_edit.clear()
        dialog._password_edit.setFocus()
        QTest.keyClicks(dialog._password_edit, "hunter2")
        self.app.processEvents()

        self.assertEqual(dialog._email_edit.text(), "me@example.com")
        self.assertEqual(dialog._password_edit.text(), "hunter2")
        worker.set_credentials.assert_not_called()
        worker.submit_login.assert_not_called()
        worker.submit_value.assert_not_called()
        worker.start.assert_not_called()
        self.assertFalse(dialog._error_label.isVisible())

    def test_validation_and_server_error_mark_only_the_failing_field(self) -> None:
        worker, dialog = self._login_dialog()
        dialog.show_step(gui.pu_login.LoginStep(kind="password"))
        dialog._email_edit.setText("me@example.com")
        dialog._password_edit.clear()
        dialog._on_primary()
        self.assertEqual(dialog._error_label.text(), "Please enter your password.")
        self.assertTrue(dialog._password_edit.property("invalid"))
        self.assertFalse(dialog._email_edit.property("invalid"))
        dialog._password_edit.setText("x")
        self.assertFalse(dialog._password_edit.property("invalid"))

        dialog.show_step(
            gui.pu_login.LoginStep(
                kind="password", error="Invalid username or password."
            )
        )
        self.assertEqual(
            dialog._error_label.text(), "Invalid username or password."
        )
        self.assertTrue(dialog._password_edit.property("invalid"))
        worker.submit_login.assert_not_called()

    def test_busy_state_ignores_extra_enter_and_restores_on_next_step(self) -> None:
        worker, dialog = self._login_dialog()
        dialog._email_edit.setText("me@example.com")
        dialog._password_edit.setText("secret")
        dialog._password_edit.setFocus()
        QTest.keyClick(dialog._password_edit, Qt.Key_Return)
        self.app.processEvents()
        self.assertFalse(dialog._primary_btn.isEnabled())
        self.assertTrue(dialog._status_label.isVisible())

        QTest.keyClick(dialog, Qt.Key_Return)
        worker.set_credentials.assert_called_once()
        worker.submit_login.assert_not_called()

        dialog.show_step(gui.pu_login.LoginStep(kind="otp"))
        self.assertTrue(dialog._primary_btn.isEnabled())
        self.assertEqual(dialog._primary_btn.text(), "Verify")
        self.assertFalse(dialog._status_label.isVisible())
        self.assertIs(dialog.focusWidget(), dialog._otp_edit)

    def test_username_error_marks_email_and_keeps_focus(self) -> None:
        worker, dialog = self._login_dialog()
        dialog._email_edit.setText("ghost@example.com")
        dialog.show_step(
            gui.pu_login.LoginStep(
                kind="username", error="Account not found."
            )
        )
        self.assertEqual(dialog._error_label.text(), "Account not found.")
        self.assertTrue(dialog._email_edit.property("invalid"))
        self.assertFalse(dialog._password_edit.property("invalid"))
        self.assertIs(dialog.focusWidget(), dialog._email_edit)

    def test_non_field_error_clears_previous_invalid_mark(self) -> None:
        worker, dialog = self._login_dialog()
        dialog.show_step(gui.pu_login.LoginStep(kind="password"))
        dialog._email_edit.setText("me@example.com")
        dialog._password_edit.clear()
        dialog._on_primary()
        self.assertTrue(dialog._password_edit.property("invalid"))

        dialog.show_step(
            gui.pu_login.LoginStep(
                kind="select", options=("Email",), error="Choose again."
            )
        )
        self.assertFalse(dialog._password_edit.property("invalid"))
        self.assertEqual(dialog._error_label.text(), "Choose again.")

    def test_login_palette_and_splitter_style_are_qss_driven(self) -> None:
        worker, dialog = self._login_dialog()
        brand = dialog._brand
        ticks = brand._ticks
        style = (Path(__file__).resolve().parent.parent / "style.qss").read_text(
            encoding="utf-8"
        )
        for token in (
            "qproperty-backgroundColor: #161513",
            'qproperty-numeralFamily: "Bahnschrift SemiBold"',
            "qproperty-numeralPixelSize: 112",
            "qproperty-activeColor: #FF611E",
            "qproperty-doneColor: rgba(255, 97, 30, 130)",
            "qproperty-idleColor: rgba(255, 255, 255, 36)",
            "QSplitter#mainSplitter::handle",
        ):
            self.assertIn(token, style)

        original = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, original)
        self.app.setStyleSheet(
            original
            + "\nQDialog#loginDialog #loginBrandPanel {"
            " qproperty-backgroundColor: #123456;"
            ' qproperty-numeralFamily: "Consolas";'
            " qproperty-numeralPixelSize: 90; }\n"
            "QDialog#loginDialog #loginStepTicks {"
            " qproperty-activeColor: #00FF00; }\n"
        )
        self.app.processEvents()
        self.assertEqual(brand.backgroundColor.name(), "#123456")
        self.assertEqual(brand.numeralFamily, "Consolas")
        self.assertEqual(brand.numeralPixelSize, 90)
        self.assertEqual(ticks.activeColor.name(), "#00ff00")

        window = self._window()
        splitter = window.findChild(gui.QSplitter, "mainSplitter")
        self.assertIsNotNone(splitter)
        self.assertEqual(splitter.styleSheet(), "")

    def test_main_header_and_cards_follow_login_theme(self) -> None:
        style = (Path(__file__).resolve().parent.parent / "style.qss").read_text(
            encoding="utf-8"
        )
        for token in (
            "#mainHeader {\n    qproperty-backgroundColor: #161513;",
            "qproperty-spineColor: #FF611E;",
            '#mainHeader QPushButton[secondary="true"] {',
            '#mainHeader QPushButton[primary="true"] {',
            '#mainHeader QPushButton[flat="true"] {',
            "QFrame#cardHeader {",
            "QFrame#cardIconTile {",
            "QLabel#cardEyebrow {",
            "QPushButton:default {",
        ):
            self.assertIn(token, style)

        window = self._window()
        header = window.findChild(gui._MainHeaderBand, "mainHeader")
        self.assertIsNotNone(header)
        self.assertEqual(header.backgroundColor.name(), "#161513")
        self.assertEqual(header.spineColor.name(), "#ff611e")

        eyebrows = sorted(
            label.text()
            for label in window.findChildren(gui.QLabel, "cardEyebrow")
        )
        self.assertEqual(
            eyebrows, ["01 / SOURCES", "02 / SETTINGS", "03 / ACTIVITY"]
        )
        titles = sorted(
            label.text()
            for label in window.findChildren(gui.QLabel)
            if label.property("panelTitle")
        )
        self.assertEqual(titles, ["Channels", "Log", "Options"])
        self.assertEqual(window._rulebox_attrs_label.text(), "RULEBOX ATTRS")

        # Header paints the ink band and orange bottom spine itself, and
        # its palette stays QSS-driven like the login brand rail.
        band = gui._MainHeaderBand()
        self.addCleanup(band.deleteLater)
        band.resize(240, 60)
        image = QImage(band.size(), QImage.Format_ARGB32)
        image.fill(0)
        band.render(image)
        self.assertEqual(image.pixelColor(3, 3).name(), "#161513")
        self.assertEqual(image.pixelColor(3, 58).name(), "#ff611e")

        original = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, original)
        self.app.setStyleSheet(
            original
            + "\n#mainHeader { qproperty-backgroundColor: #123456;"
            " qproperty-spineColor: #00FF00; }\n"
        )
        self.app.processEvents()
        self.assertEqual(header.backgroundColor.name(), "#123456")
        self.assertEqual(header.spineColor.name(), "#00ff00")

    def test_output_dir_field_shows_start_of_long_path(self) -> None:
        window = self._window()
        self.assertEqual(window._out_edit.cursorPosition(), 0)

        long_dir = self.tmp / "a_very_long_directory_name" / "nested" / "output"
        custom = self._window(PipelineOptions(out_dir=long_dir))
        self.assertEqual(custom._out_edit.text(), str(long_dir))
        self.assertEqual(custom._out_edit.cursorPosition(), 0)

    def test_app_icon_assets_load_and_windows_use_icon(self) -> None:
        icon = gui._app_icon()
        self.assertFalse(icon.isNull())
        self.assertFalse(icon.pixmap(32, 32).isNull())

        window = self._window()
        self.assertFalse(window.windowIcon().isNull())
        self.assertFalse(window.windowIcon().pixmap(32, 32).isNull())

        worker = gui.LoginWorker(self.tmp / "auth.json")
        self.addCleanup(worker.deleteLater)
        dialog = gui.LoginDialog(worker)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.reject)
        self.assertFalse(dialog.windowIcon().isNull())

    def test_warning_and_question_boxes_carry_app_icon(self) -> None:
        box = gui._build_message_box(
            None,
            gui.QMessageBox.Warning,
            "API error",
            "Something failed",
        )
        self.addCleanup(box.deleteLater)
        self.assertFalse(box.windowIcon().isNull())
        self.assertEqual(box.windowTitle(), "API error")
        self.assertEqual(box.text(), "Something failed")
        self.assertEqual(box.icon(), gui.QMessageBox.Warning)

    def test_gui_split_modules_and_legacy_reexports(self) -> None:
        from core.version import APP_VERSION
        from ui import login, theme, widgets, worker

        self.assertIs(gui.AttrMapGetterWindow, main_window.AttrMapGetterWindow)
        self.assertIs(gui.LoginDialog, login.LoginDialog)
        self.assertIs(gui.LoginWorker, login.LoginWorker)
        self.assertIs(gui.PipelineWorker, worker.PipelineWorker)
        self.assertIs(gui._MainHeaderBand, widgets._MainHeaderBand)
        self.assertIs(gui._LoginBrandPanel, widgets._LoginBrandPanel)
        self.assertIs(gui._question, theme._question)
        self.assertIs(gui._load_stylesheet, theme._load_stylesheet)
        self.assertEqual(gui.run.__module__, "ui.gui")
        self.assertEqual(gui.AttrMapGetterWindow.__module__, "ui.main_window")
        self.assertEqual(gui.LoginDialog.__module__, "ui.login")
        self.assertEqual(gui._MainHeaderBand.__module__, "ui.widgets")
        self.assertEqual(gui.APP_VERSION, APP_VERSION)


if __name__ == "__main__":
    unittest.main()
