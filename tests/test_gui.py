from __future__ import annotations

import os
import re
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication,
        QFrame,
        QMessageBox,
        QPushButton,
        QScrollArea,
        QTreeWidgetItem,
    )

    from ui import gui, main_window

    HAS_GUI = True
except Exception:  # noqa: BLE001
    HAS_GUI = False

from core.models import (
    Channel,
    ChannelResult,
    PipelineOptions,
    Project,
    Site,
)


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
        self._real_bootstrap = gui.AttrMapGetterWindow._bootstrap
        bootstrap = mock.patch.object(gui.AttrMapGetterWindow, "_bootstrap")
        bootstrap.start()
        self.addCleanup(bootstrap.stop)
        # Isolate tests from a developer's saved config/ui_state.ini.
        load_state = mock.patch.object(
            main_window, "load_ui_state", return_value=main_window.UiState()
        )
        load_state.start()
        self.addCleanup(load_state.stop)
        save_state = mock.patch.object(main_window, "save_ui_state")
        save_state.start()
        self.addCleanup(save_state.stop)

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

    def test_tree_branch_states_match_row_selection_styles(self) -> None:
        style = (Path(__file__).resolve().parent.parent / "style.qss").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "QTreeView::branch:hover {\n    background: #F8F4ED;\n}",
            style,
        )
        self.assertIn(
            "QTreeView::branch:selected {\n    background: #F3E5D9;\n}",
            style,
        )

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

    def test_site_rule_mapping_checkbox_restore_save_and_initial_override(
        self,
    ) -> None:
        window = self._window()
        self.assertEqual(
            window._site_mapping_check.text(), "Site Rule Mapping Only"
        )
        self.assertFalse(window._site_mapping_check.isChecked())
        self.assertIn("site-level", window._site_mapping_check.toolTip())
        with mock.patch.object(
            main_window,
            "load_ui_state",
            return_value=main_window.UiState(site_rule_mapping_only=True),
        ):
            window._restore_ui_state()
        self.assertTrue(window._site_mapping_check.isChecked())
        with mock.patch.object(main_window, "save_ui_state") as save:
            window._save_ui_state()
        self.assertTrue(save.call_args.args[0].site_rule_mapping_only)

        window._site_mapping_check.setChecked(False)
        window._apply_initial_options(
            PipelineOptions(site_rule_mapping_only=True)
        )
        self.assertTrue(window._site_mapping_check.isChecked())

    def test_start_passes_site_rule_mapping_only_option(self) -> None:
        from tests import make_selection

        window = self._window()
        captured: list[PipelineOptions] = []
        window._collect_selections = lambda: [make_selection("500")]  # type: ignore[method-assign]
        window._begin_pipeline = lambda selections, opts: captured.append(opts)  # type: ignore[method-assign]
        window._out_edit.setText(str(self.tmp))
        window._site_mapping_check.setChecked(True)
        window._on_start_clicked()

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0].site_rule_mapping_only)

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
        self.assertEqual(window._progress_label.text(), "2 / 5 channels")
        self.assertEqual(window._status_value.text(), "Writing")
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
        actions: list[list] = []

        def reply(parent, title, msg, action_list):
            actions.append(action_list)
            calls.append((title, msg))
            return None

        with mock.patch.object(
            main_window, "_information_with_actions", side_effect=reply
        ):
            window._on_succeeded([ok, cancelled], [self.tmp / "report.xlsx"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "Cancelled")
        self.assertEqual(actions, [[("open", "Open reports folder")]])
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

    def test_result_dialog_opens_reports_folder(self) -> None:
        from tests import make_selection

        window = self._window()
        reports_dir = self.tmp / "reports"
        reports_dir.mkdir()
        window._active_reports_dir = reports_dir
        ok = ChannelResult(
            selection=make_selection("500", channel_name="Feed OK"),
            rows=[["Imp", "R", "Inter", "Main Source"]],
            has_export=False,
        )
        failed = ChannelResult(
            selection=make_selection("501", channel_name="Feed Bad"),
            error="HTTP 500",
        )
        opened: list[Path] = []

        def open_folder(path):
            opened.append(path)
            return True

        with mock.patch.object(
            main_window,
            "_information_with_actions",
            return_value="open",
        ) as info, mock.patch.object(
            main_window, "_open_local_folder", side_effect=open_folder
        ):
            window._on_succeeded([ok], [reports_dir / "Feed OK__20261220.xlsx"])
        self.assertEqual(info.call_count, 1)
        self.assertEqual(
            info.call_args.args[3], [("open", "Open reports folder")]
        )
        self.assertEqual(opened, [reports_dir])

        opened.clear()
        with mock.patch.object(
            main_window,
            "_warning_with_actions",
            return_value="open",
        ) as warning, mock.patch.object(
            main_window, "_open_local_folder", side_effect=open_folder
        ):
            window._on_succeeded([failed], [])
        self.assertEqual(warning.call_count, 1)
        self.assertEqual(
            warning.call_args.args[3], [("open", "Open reports folder")]
        )
        self.assertEqual(opened, [reports_dir])

    def test_open_reports_folder_handles_missing_and_failed_open(self) -> None:
        window = self._window()
        warnings: list[tuple[str, str]] = []

        def record(parent, title, msg):
            warnings.append((title, msg))

        missing = self.tmp / "missing"
        with mock.patch.object(
            main_window, "_warning", side_effect=record
        ), mock.patch.object(main_window, "_open_local_folder") as opener:
            window._open_reports_folder(missing)
        self.assertEqual(len(warnings), 1)
        self.assertIn("does not exist", warnings[0][1])
        opener.assert_not_called()

        existing = self.tmp / "reports"
        existing.mkdir()
        warnings.clear()
        with mock.patch.object(
            main_window, "_warning", side_effect=record
        ), mock.patch.object(
            main_window, "_open_local_folder", return_value=False
        ):
            window._open_reports_folder(existing)
        self.assertEqual(len(warnings), 1)
        self.assertIn(str(existing), warnings[0][1])

    def test_search_is_debounced_and_notes_loaded_nodes_only(self) -> None:
        window = self._window()
        self.assertIn("loaded", window._search_edit.placeholderText().lower())
        tooltip = window._search_edit.toolTip().lower()
        self.assertIn("loaded", tooltip)
        self.assertIn("expand", tooltip)

        tree = window._tree
        project = QTreeWidgetItem(tree)
        project.setText(0, "Alpha Project")
        project.setData(0, Qt.UserRole, {"type": "project", "id": "p1"})
        site = QTreeWidgetItem(project)
        site.setText(0, "Beta Site")
        site.setData(0, Qt.UserRole, {"type": "site", "id": "s1"})

        window._search_edit.setText("alpha")
        self.app.processEvents()
        # Debounced: the tree is not filtered until the timer fires.
        self.assertTrue(window._search_timer.isActive())
        self.assertFalse(project.isHidden())
        QTest.qWait(300)
        self.assertFalse(project.isHidden())
        self.assertTrue(site.isHidden())

        window._search_edit.setText("zzz")
        self.app.processEvents()
        self.assertFalse(project.isHidden())
        QTest.qWait(300)
        self.assertTrue(project.isHidden())

        window._search_edit.setText("")
        QTest.qWait(300)
        self.assertFalse(project.isHidden())
        self.assertFalse(site.isHidden())

    def test_refresh_checkbox_names_all_caches(self) -> None:
        window = self._window()
        self.assertEqual(
            window._refresh_check.text(),
            "Refresh all caches (HTML + Twig + rulebox)",
        )
        tip = window._refresh_check.toolTip().lower()
        for word in ("html", "twig", "rulebox"):
            self.assertIn(word, tip)

    def test_saved_ui_state_is_restored_on_startup(self) -> None:
        state = main_window.UiState(
            out_dir=str(self.tmp / "saved_out"),
            refresh=True,
            group_by_site=False,
            rulebox_enabled=True,
            rulebox_intermediate=True,
            rulebox_attrs="a, b",
            rulebox_attr_match="broad",
        )
        with mock.patch.object(
            main_window, "load_ui_state", return_value=state
        ):
            window = self._window()
        self.assertEqual(window._out_edit.text(), str(self.tmp / "saved_out"))
        self.assertTrue(window._refresh_check.isChecked())
        self.assertFalse(window._group_site_check.isChecked())
        self.assertTrue(window._rulebox_check.isChecked())
        self.assertTrue(window._rulebox_inter_check.isChecked())
        self.assertTrue(window._rulebox_inter_check.isEnabled())
        self.assertEqual(window._rulebox_attrs_edit.text(), "a, b")
        self.assertEqual(
            window._rulebox_attr_match_combo.currentData(), "broad"
        )

    def test_cli_options_override_saved_state_only_when_non_default(self) -> None:
        state = main_window.UiState(
            out_dir=str(self.tmp / "saved_out"),
            refresh=True,
            group_by_site=True,
            rulebox_enabled=True,
            rulebox_attrs="saved",
            rulebox_attr_match="exact",
        )
        with mock.patch.object(
            main_window, "load_ui_state", return_value=state
        ):
            # A default PipelineOptions keeps the remembered card values.
            restored = self._window(PipelineOptions())
            self.assertEqual(
                restored._out_edit.text(), str(self.tmp / "saved_out")
            )
            self.assertTrue(restored._refresh_check.isChecked())
            self.assertEqual(restored._rulebox_attrs_edit.text(), "saved")

            # Explicit non-default CLI values override them for this launch.
            custom = self._window(
                PipelineOptions(
                    out_dir=self.tmp / "cli_out",
                    group_by_site=False,
                    rulebox_stages=("export",),
                    rulebox_attrs=("x",),
                    rulebox_attr_match="broad",
                )
            )
        self.assertEqual(custom._out_edit.text(), str(self.tmp / "cli_out"))
        self.assertTrue(custom._refresh_check.isChecked())
        self.assertFalse(custom._group_site_check.isChecked())
        self.assertTrue(custom._rulebox_check.isChecked())
        self.assertFalse(custom._rulebox_inter_check.isChecked())
        self.assertEqual(custom._rulebox_attrs_edit.text(), "x")
        self.assertEqual(
            custom._rulebox_attr_match_combo.currentData(), "broad"
        )

    def test_close_saves_ui_state(self) -> None:
        window = self._window()
        window._out_edit.setText(str(self.tmp / "my_out"))
        window._refresh_check.setChecked(True)
        window._group_site_check.setChecked(False)
        window._rulebox_attrs_edit.setText("attr_a")
        window._rulebox_attr_match_combo.setCurrentIndex(
            window._rulebox_attr_match_combo.findData("broad")
        )
        captured: list = []
        with mock.patch.object(
            main_window, "save_ui_state", side_effect=captured.append
        ):
            window.show()
            window.close()
        self.assertEqual(len(captured), 1)
        state = captured[0]
        self.assertEqual(state.out_dir, str(self.tmp / "my_out"))
        self.assertTrue(state.refresh)
        self.assertFalse(state.group_by_site)
        self.assertEqual(state.rulebox_attrs, "attr_a")
        self.assertEqual(state.rulebox_attr_match, "broad")
        self.assertFalse(state.geometry.isEmpty())
        self.assertFalse(state.splitter_state.isEmpty())

    def test_login_tooltip_ignores_saved_cookie_expiry(self) -> None:
        window = self._window()
        window._session_ok = True
        with mock.patch.object(
            main_window.pu_session,
            "session_remaining_minutes",
            side_effect=AssertionError("cookie expiry must not be consulted"),
        ):
            window._refresh_login_button()
        self.assertEqual(
            window._login_button.toolTip(),
            "Session is active. Click to sign in again.",
        )
        self.assertEqual(window._session_badge.text(), "● Signed in")
        self.assertTrue(bool(window._session_badge.property("signedIn")))
        self.assertFalse(hasattr(window, "_log_session_expiry"))
        self.assertFalse(hasattr(window, "_check_session_before_start"))

    def test_login_worker_uses_default_verification_page(self) -> None:
        worker = gui.LoginWorker(self.tmp / "auth.json")
        self.addCleanup(worker.deleteLater)
        self.assertEqual(worker.url, gui.pu_login.DEFAULT_URL)
        captured: dict = {}

        class _DoneFlow:
            def __init__(self, **kwargs) -> None:
                captured.update(kwargs)

            def start(self):
                return gui.pu_login.LoginStep(kind="done", message="ok")

        with mock.patch.object(
            gui.pu_login,
            "LoginFlow",
            side_effect=lambda **kwargs: _DoneFlow(**kwargs),
        ):
            worker.run()
        self.assertEqual(captured["url"], gui.pu_login.DEFAULT_URL)
        self.assertEqual(captured["out"], self.tmp / "auth.json")

    def test_login_worker_accepts_custom_verification_page(self) -> None:
        target = "https://df.example.test/login"
        worker = gui.LoginWorker(self.tmp / "auth2.json", url=target)
        self.addCleanup(worker.deleteLater)
        self.assertEqual(worker.url, target)

    def test_start_is_not_blocked_by_saved_cookie_expiry(self) -> None:
        window = self._window()
        collected = mock.Mock(return_value=[])
        window._collect_selections = collected  # type: ignore[method-assign]
        with mock.patch.object(
            main_window.pu_session,
            "session_remaining_minutes",
            side_effect=AssertionError("cookie expiry must not block Start"),
        ), mock.patch.object(
            main_window, "_question"
        ) as question, mock.patch.object(
            main_window, "_information"
        ) as info:
            window._on_start_clicked()
        question.assert_not_called()
        collected.assert_called_once()
        info.assert_called_once()

    def test_session_expired_focus_warning_asks_to_login_at_finish(self) -> None:
        window = self._window()
        window._on_rulebox_progress(
            0,
            0,
            0,
            0,
            "[WARN] rulebox export/sku: session expired (login redirect)",
        )
        self.assertTrue(window._auth_failure_seen)
        with mock.patch.object(
            main_window, "_question", return_value=QMessageBox.Yes
        ) as question, mock.patch.object(
            window, "_on_login_clicked"
        ) as login, mock.patch.object(window, "_refresh_start_enabled"):
            window._on_succeeded([], [])
        question.assert_called_once()
        self.assertEqual(question.call_args.args[1], "Session may have expired")
        login.assert_called_once()
        self.assertFalse(window._session_ok)

    def test_failed_dialog_lists_failures_and_retries_only_failed(self) -> None:
        from tests import make_selection

        window = self._window()
        opts = PipelineOptions(out_dir=self.tmp)
        window._active_run_options = opts
        window._active_reports_dir = opts.report_dir
        reports_dir = opts.report_dir
        reports_dir.mkdir(parents=True)
        ok = ChannelResult(
            selection=make_selection("500", channel_name="Feed OK"),
            rows=[["Imp", "R", "Inter", "Main Source"]],
            has_export=False,
        )
        failed = ChannelResult(
            selection=make_selection("501", channel_name="Feed Bad"),
            error="HTTP 500 from overview",
        )
        dialogs: list[tuple[str, str, list]] = []

        def reply(parent, title, msg, actions):
            dialogs.append((title, msg, actions))
            return "retry"

        with mock.patch.object(
            main_window, "_information_with_actions", side_effect=reply
        ), mock.patch.object(window, "_begin_pipeline") as begin:
            window._on_succeeded(
                [ok, failed], [reports_dir / "Feed OK__20261220.xlsx"]
            )
            self.app.processEvents()
        self.assertEqual(dialogs[0][0], "Reports ready")
        msg = dialogs[0][1]
        self.assertIn("1 channel(s) failed", msg)
        self.assertIn("Feed Bad (501): HTTP 500 from overview", msg)
        actions = dialogs[0][2]
        self.assertEqual(
            [label for _key, label in actions],
            ["Retry failed", "Open reports folder"],
        )
        begin.assert_called_once()
        args, kwargs = begin.call_args
        self.assertEqual([s.channel_id for s in args[0]], ["501"])
        self.assertIs(args[1], opts)
        self.assertTrue(kwargs.get("retry"))

    def test_all_failed_dialog_offers_retry_and_all_failed_logs_list(self) -> None:
        from tests import make_selection

        window = self._window()
        opts = PipelineOptions(out_dir=self.tmp)
        window._active_run_options = opts
        window._active_reports_dir = opts.report_dir
        failed = ChannelResult(
            selection=make_selection("502", channel_name="Feed Broken"),
            error="HTTP 403 forbidden",
        )
        dialogs: list[tuple[str, str, list]] = []

        def reply(parent, title, msg, actions):
            dialogs.append((title, msg, actions))
            return "retry"

        # Error contains 403, so the auth question also appears; answer No.
        with mock.patch.object(
            main_window, "_question", return_value=QMessageBox.No
        ), mock.patch.object(
            main_window, "_warning_with_actions", side_effect=reply
        ), mock.patch.object(window, "_begin_pipeline") as begin:
            window._on_succeeded([failed], [])
            self.app.processEvents()
        self.assertEqual(dialogs[0][0], "All channels failed")
        self.assertIn("Feed Broken (502): HTTP 403 forbidden", dialogs[0][1])
        self.assertEqual(
            [label for _key, label in dialogs[0][2]],
            ["Retry failed", "Open reports folder"],
        )
        begin.assert_called_once()
        self.assertEqual(begin.call_args.args[0][0].channel_id, "502")
        self.assertTrue(begin.call_args.kwargs.get("retry"))

    def test_retry_waits_for_worker_finished_when_still_running(self) -> None:
        from tests import make_selection

        window = self._window()
        opts = PipelineOptions(out_dir=self.tmp)
        window._active_run_options = opts
        window._active_reports_dir = opts.report_dir
        failed = ChannelResult(
            selection=make_selection("503", channel_name="Feed Late"),
            error="timeout",
        )
        window._worker = mock.Mock()  # worker still seen as running
        with mock.patch.object(
            main_window,
            "_warning_with_actions",
            return_value="retry",
        ), mock.patch.object(window, "_begin_pipeline") as begin:
            window._on_succeeded([failed], [])
            self.app.processEvents()
            begin.assert_not_called()
            self.assertIsNotNone(window._pending_retry)
            window._on_worker_finished()
            self.app.processEvents()
        begin.assert_called_once()
        self.assertTrue(begin.call_args.kwargs.get("retry"))

    def test_format_failed_channels_caps_entries_and_error_length(self) -> None:
        from tests import make_selection

        results = [
            ChannelResult(
                selection=make_selection(
                    str(600 + i), channel_name=f"Feed {i}"
                ),
                error="x" * 300 if i == 0 else "boom",
            )
            for i in range(12)
        ]
        text = main_window._format_failed_channels(results)
        lines = text.splitlines()
        self.assertEqual(len(lines), 11)
        self.assertEqual(lines[0], "  - Feed 0 (600): " + "x" * 159 + "…")
        self.assertEqual(lines[-1], "  … (+2 more; see _errors.xlsx)")

    def test_open_local_folder_resolves_relative_path(self) -> None:
        from ui import theme

        with mock.patch.object(
            theme.QDesktopServices, "openUrl", return_value=True
        ) as open_url:
            self.assertTrue(
                main_window._open_local_folder(Path("relative") / "dir")
            )
        url = open_url.call_args.args[0]
        opened = Path(url.toLocalFile())
        self.assertTrue(opened.is_absolute())
        self.assertEqual(opened.resolve(), (Path("relative") / "dir").resolve())

    def test_message_with_actions_returns_clicked_action_key(self) -> None:
        from ui import theme

        fake = mock.MagicMock()
        fake.addButton.side_effect = lambda label, _role: f"btn:{label}"
        fake.clickedButton.return_value = "btn:Retry failed"
        actions = [("retry", "Retry failed"), ("open", "Open reports folder")]
        with mock.patch.object(
            theme, "_build_message_box", return_value=fake
        ) as builder:
            self.assertEqual(
                theme._information_with_actions(None, "T", "M", actions),
                "retry",
            )
        builder.assert_called_once_with(
            None,
            gui.QMessageBox.Information,
            "T",
            "M",
            gui.QMessageBox.Ok,
            gui.QMessageBox.Ok,
        )
        self.assertEqual(fake.addButton.call_count, 2)
        fake.addButton.assert_any_call(
            "Retry failed", gui.QMessageBox.ActionRole
        )
        fake.addButton.assert_any_call(
            "Open reports folder", gui.QMessageBox.ActionRole
        )
        fake.exec.assert_called_once_with()

        # Clicking Ok (a standard button not in the map) returns None.
        fake.clickedButton.return_value = object()
        with mock.patch.object(theme, "_build_message_box", return_value=fake):
            self.assertIsNone(
                theme._information_with_actions(None, "T", "M", actions)
            )

        fake.clickedButton.return_value = None
        with mock.patch.object(
            theme, "_build_message_box", return_value=fake
        ) as warning_builder:
            self.assertIsNone(
                theme._warning_with_actions(None, "T", "M", actions)
            )
        self.assertEqual(
            warning_builder.call_args.args[1], gui.QMessageBox.Warning
        )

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
        self.assertEqual(
            window._progress_label.text(),
            "3 / 60 feeds · 120 / 1200 requests",
        )
        self.assertEqual(window._status_value.text(), "Rulebox")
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

    def test_options_card_has_reload_and_cache_buttons(self) -> None:
        window = self._window()
        self.assertIn("settings.json", window._reload_config_button.toolTip())
        self.assertIn("cached", window._cache_button.toolTip().lower())
        style = (Path(__file__).resolve().parent.parent / "style.qss").read_text(
            encoding="utf-8"
        )
        self.assertIn("QDialog#cacheDialog", style)

    def test_reload_config_updates_defaults_and_logs_changes(self) -> None:
        import copy

        old = main_window.pu_settings.load_settings()
        new = copy.deepcopy(old)
        new["paths"]["out_dir"] = str(self.tmp / "new_out")
        new["report"]["group_by_site"] = False
        window = self._window()
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value=old
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", return_value=new
        ) as reload_mock, mock.patch.object(
            main_window, "_information"
        ) as info:
            window._on_reload_config_clicked()
        reload_mock.assert_called_once_with()
        self.assertEqual(window._out_edit.text(), str(self.tmp / "new_out"))
        self.assertFalse(window._group_site_check.isChecked())
        title = info.call_args.args[1]
        text = info.call_args.args[2]
        self.assertEqual(title, "Config reloaded")
        self.assertIn("paths.out_dir", text)
        self.assertIn("report.group_by_site", text)
        self.assertIn("Output dir default updated", text)
        self.assertIn("site subfolders default updated to off", text)
        log_text = window._log_view.toPlainText()
        self.assertIn("Settings reloaded (2 change(s))", log_text)

    def test_reload_config_keeps_custom_out_dir(self) -> None:
        import copy

        old = main_window.pu_settings.load_settings()
        new = copy.deepcopy(old)
        new["paths"]["out_dir"] = str(self.tmp / "new_out")
        window = self._window()
        custom = str(self.tmp / "custom_out")
        window._out_edit.setText(custom)
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value=old
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", return_value=new
        ), mock.patch.object(
            main_window, "_information"
        ) as info:
            window._on_reload_config_clicked()
        self.assertEqual(window._out_edit.text(), custom)
        self.assertIn("Output dir kept as", info.call_args.args[2])

    def test_reload_config_error_keeps_settings_and_warns(self) -> None:
        window = self._window()
        before = window._out_edit.text()
        error = main_window.pu_settings.SettingsError(
            "Invalid JSON in settings.json: bad"
        )
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value={}
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", side_effect=error
        ), mock.patch.object(main_window, "_warning") as warn:
            window._on_reload_config_clicked()
        warn.assert_called_once()
        self.assertEqual(warn.call_args.args[1], "Config reload failed")
        self.assertIn("previous settings remain active", warn.call_args.args[2])
        self.assertIn("Invalid JSON", warn.call_args.args[2])
        self.assertEqual(window._out_edit.text(), before)
        self.assertIn(
            "Config reload failed", window._log_view.toPlainText()
        )

    def test_reload_config_blocked_while_task_running(self) -> None:
        window = self._window()
        window._worker = mock.Mock()
        with mock.patch.object(main_window, "_warning") as warn, mock.patch.object(
            main_window.pu_settings, "reload_settings"
        ) as reload_mock:
            window._on_reload_config_clicked()
        reload_mock.assert_not_called()
        self.assertEqual(warn.call_args.args[1], "Cannot reload config")

        window._worker = None
        window._fetching_worker = True
        with mock.patch.object(main_window, "_warning") as warn, mock.patch.object(
            main_window.pu_settings, "reload_settings"
        ) as reload_mock:
            window._on_reload_config_clicked()
        reload_mock.assert_not_called()
        self.assertEqual(warn.call_args.args[1], "Cannot reload config")

    def test_reload_config_rebuilds_api_client_when_hosts_change(self) -> None:
        import copy

        old = main_window.pu_settings.load_settings()
        new = copy.deepcopy(old)
        new["hosts"]["api_base_url"] = "https://api.example.test"
        new["hosts"]["dataflow_base_url"] = "https://df.example.test"
        window = self._window()
        window._credentials = {
            "token": "old",
            "base_url": old["hosts"]["api_base_url"],
            "dataflow_base_url": old["hosts"]["dataflow_base_url"],
        }
        window._client = mock.Mock()
        creds = {
            "token": "new-token",
            "base_url": "https://api.example.test",
            "dataflow_base_url": "https://df.example.test",
        }
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value=old
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", return_value=new
        ), mock.patch.object(
            main_window, "load_credentials", return_value=creds
        ), mock.patch.object(
            main_window, "_information"
        ) as info:
            window._on_reload_config_clicked()
        self.assertEqual(window._base_url, "https://api.example.test")
        self.assertEqual(window._dataflow_base_url, "https://df.example.test")
        self.assertIsInstance(window._client, main_window.pu_api.PuApiClient)
        text = info.call_args.args[2]
        self.assertIn("API client reloaded", text)
        self.assertIn(
            "Dataflow base URL is now https://df.example.test", text
        )

    def test_reload_config_starts_project_load_when_client_was_missing(
        self,
    ) -> None:
        import copy

        old = main_window.pu_settings.load_settings()
        new = copy.deepcopy(old)
        new["hosts"]["api_base_url"] = "https://api.example.test"
        window = self._window()
        self.assertIsNone(window._client)
        creds = {
            "token": "new-token",
            "base_url": "https://api.example.test",
            "dataflow_base_url": old["hosts"]["dataflow_base_url"],
        }
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value=old
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", return_value=new
        ), mock.patch.object(
            main_window, "load_credentials", return_value=creds
        ), mock.patch.object(
            main_window.AttrMapGetterWindow, "_load_projects"
        ) as load_projects, mock.patch.object(
            main_window, "_information"
        ) as info:
            window._on_reload_config_clicked()
        load_projects.assert_called_once_with()
        self.assertIsNotNone(window._client)
        self.assertIn(
            "Loading projects with the new client",
            info.call_args.args[2],
        )

    def test_reload_config_rechecks_auth_file_when_path_changes(self) -> None:
        import copy

        old = main_window.pu_settings.load_settings()
        new = copy.deepcopy(old)
        new["paths"]["auth_file"] = "custom_auth.json"
        window = self._window()
        window._session_ok = True
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value=old
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", return_value=new
        ), mock.patch.object(
            main_window.pu_session, "session_exists", return_value=False
        ) as exists, mock.patch.object(
            main_window, "_information"
        ) as info:
            window._on_reload_config_clicked()
        exists.assert_called_once_with()
        self.assertFalse(window._session_ok)
        text = info.call_args.args[2]
        self.assertIn("Auth file is now", text)
        self.assertIn("missing; click Sign in", text)

    def test_open_cache_manager_passes_current_out_dir_and_logs_clears(
        self,
    ) -> None:
        window = self._window()
        window._out_edit.setText(str(self.tmp / "cache_out"))
        fake_dialog = mock.Mock()
        fake_dialog.exec.return_value = 0
        with mock.patch.object(
            main_window, "CacheManagerDialog", return_value=fake_dialog
        ) as dialog_cls:
            window._on_open_cache_manager_clicked()
        self.assertIs(dialog_cls.call_args.args[0], window)
        self.assertEqual(dialog_cls.call_args.args[1], self.tmp / "cache_out")
        kwargs = dialog_cls.call_args.kwargs
        self.assertFalse(kwargs["is_busy"]())
        window._worker = mock.Mock()
        self.assertTrue(kwargs["is_busy"]())
        kwargs["on_cleared"]("Cleared 2 file(s) (1.0 KB).")
        self.assertIn("Cleared 2 file(s)", window._log_view.toPlainText())
        fake_dialog.exec.assert_called_once_with()
        fake_dialog.deleteLater.assert_called_once_with()

    @staticmethod
    def _channels():
        def make(cid: str, name: str, fmt: str, active: bool) -> Channel:
            return Channel(
                id=cid,
                name=name,
                site_id="s1",
                site_name="Site One",
                project_id="p1",
                project_name="Alpha Project",
                url=f"https://example.test/{cid}.{fmt}",
                fmt=fmt,
                active=active,
            )

        return [
            make("c1", "Main feed", "csv", True),
            make("c2", "Legacy XML", "xml", False),
            make("c3", "Promo feed", "csv", True),
        ]

    def _seed_channels(self, window):
        project = Project(id="p1", name="Alpha Project")
        site = Site(id="s1", title="Site One", project_id="p1")
        window._dataflow_base_url = "https://df.example"
        window._on_projects_loaded([project])
        project_item = window._tree.topLevelItem(0)
        window._populate_sites(project_item, project, [site])
        site_item = project_item.child(0)
        window._populate_channels(site_item, site, self._channels())
        items = {}
        for i in range(site_item.childCount()):
            child = site_item.child(i)
            info = child.data(0, Qt.UserRole) or {}
            items[info.get("id")] = child
        return project_item, site_item, items

    def test_active_only_chip_is_wired_and_defaults_off(self) -> None:
        window = self._window()
        button = window._active_only_button
        self.assertEqual(button.objectName(), "scopeSwitch")
        self.assertEqual(button.text(), "ACTIVE ONLY")
        self.assertTrue(button.isCheckable())
        self.assertFalse(button.isChecked())
        self.assertFalse(button.icon().isNull())
        self.assertIn("active", button.accessibleName().lower())
        tip = button.toolTip().lower()
        self.assertIn("inactive", tip)
        self.assertIn("hidden", tip)
        self.assertEqual(
            window._tree_hint.text(), main_window.DEFAULT_TREE_HINT
        )
        self.assertTrue(window._active_only_count.isHidden())
        root = Path(__file__).resolve().parent.parent
        style = (root / "style.qss").read_text(encoding="utf-8")
        self.assertIn("QPushButton#scopeSwitch", style)
        self.assertIn("QPushButton#scopeSwitch:checked", style)
        for name in ("lamp_off.svg", "lamp_on.svg"):
            self.assertTrue((root / "ui" / "icons" / name).exists())

    def test_active_only_hides_inactive_and_updates_hint(self) -> None:
        window = self._window()
        project_item, site_item, items = self._seed_channels(window)
        self.assertFalse(items["c2"].isHidden())
        off_img = window._active_only_button.icon().pixmap(8, 8).toImage()

        window._active_only_button.setChecked(True)
        self.app.processEvents()
        self.assertTrue(items["c2"].isHidden())
        self.assertFalse(items["c1"].isHidden())
        self.assertFalse(items["c3"].isHidden())
        self.assertFalse(site_item.isHidden())
        self.assertFalse(project_item.isHidden())
        on_img = window._active_only_button.icon().pixmap(8, 8).toImage()
        self.assertNotEqual(on_img, off_img)
        self.assertEqual(window._active_only_count.text(), "1 hidden")
        self.assertFalse(window._active_only_count.isHidden())
        self.assertEqual(
            window._tree_hint.text(), main_window.DEFAULT_TREE_HINT
        )

        window._active_only_button.setChecked(False)
        self.app.processEvents()
        self.assertFalse(items["c2"].isHidden())
        self.assertTrue(window._active_only_count.isHidden())
        self.assertEqual(
            window._tree_hint.text(), main_window.DEFAULT_TREE_HINT
        )
        self.assertEqual(
            window._active_only_button.icon().pixmap(8, 8).toImage(),
            off_img,
        )

    def test_active_only_combines_with_search(self) -> None:
        window = self._window()
        project_item, site_item, items = self._seed_channels(window)
        window._active_only_button.setChecked(True)

        window._search_edit.setText("legacy")
        QTest.qWait(300)
        self.assertTrue(items["c2"].isHidden())
        self.assertTrue(site_item.isHidden())
        self.assertTrue(project_item.isHidden())
        self.assertIs(
            window._tree_stack.currentWidget(), window._tree_empty_page
        )
        self.assertIn(
            "expand a project or site", window._tree_empty_text.text()
        )
        self.assertIn("ACTIVE ONLY", window._tree_empty_text.text())

        window._search_edit.setText("main")
        QTest.qWait(300)
        self.assertFalse(items["c1"].isHidden())
        self.assertTrue(items["c2"].isHidden())
        self.assertTrue(items["c3"].isHidden())
        self.assertFalse(site_item.isHidden())
        self.assertTrue(site_item.isExpanded())

        # Clearing the search must not reveal hidden inactive channels.
        window._search_edit.setText("")
        QTest.qWait(300)
        self.assertFalse(items["c1"].isHidden())
        self.assertTrue(items["c2"].isHidden())
        self.assertFalse(items["c3"].isHidden())

        window._active_only_button.setChecked(False)
        self.assertFalse(items["c2"].isHidden())

    def test_active_only_hides_channels_loaded_after_toggle(self) -> None:
        window = self._window()
        window._active_only_button.setChecked(True)
        self.assertEqual(window._active_only_count.text(), "none hidden")
        self.assertFalse(window._active_only_count.isHidden())
        _project, _site, items = self._seed_channels(window)
        self.assertTrue(items["c2"].isHidden())
        self.assertFalse(items["c1"].isHidden())
        self.assertEqual(window._active_only_count.text(), "1 hidden")

    def test_active_only_excludes_checked_inactive_without_clearing_checks(
        self,
    ) -> None:
        window = self._window()
        _project, site_item, items = self._seed_channels(window)
        site_item.setCheckState(0, Qt.Checked)
        self.app.processEvents()
        for cid in ("c1", "c2", "c3"):
            self.assertEqual(items[cid].checkState(0), Qt.Checked)
        self.assertEqual(
            [s.channel_id for s in window._collect_selections()],
            ["c1", "c2", "c3"],
        )

        window._active_only_button.setChecked(True)
        self.app.processEvents()
        self.assertEqual(
            [s.channel_id for s in window._collect_selections()],
            ["c1", "c3"],
        )
        self.assertEqual(window._count_skipped_inactive_checked(), 1)
        # Lens semantics: the hidden row keeps its check state.
        self.assertEqual(items["c2"].checkState(0), Qt.Checked)

        window._active_only_button.setChecked(False)
        self.app.processEvents()
        self.assertEqual(
            [s.channel_id for s in window._collect_selections()],
            ["c1", "c2", "c3"],
        )
        self.assertEqual(window._count_skipped_inactive_checked(), 0)

    def test_start_with_active_only_passes_only_active_channels(self) -> None:
        window = self._window()
        window._session_ok = True
        window._client = mock.Mock()
        window._out_edit.setText(str(self.tmp))
        _project, site_item, _items = self._seed_channels(window)
        site_item.setCheckState(0, Qt.Checked)
        self.app.processEvents()
        window._active_only_button.setChecked(True)

        captured: list = []
        window._begin_pipeline = lambda selections, opts: captured.append(
            (selections, opts)
        )
        window._on_start_clicked()
        self.assertEqual(len(captured), 1)
        selections, _opts = captured[0]
        self.assertEqual(
            [s.channel_id for s in selections], ["c1", "c3"]
        )

    def test_begin_pipeline_logs_skipped_inactive_channels(self) -> None:
        window = self._window()
        _project, site_item, _items = self._seed_channels(window)
        site_item.setCheckState(0, Qt.Checked)
        self.app.processEvents()
        window._active_only_button.setChecked(True)
        selections = window._collect_selections()
        self.assertEqual(
            [s.channel_id for s in selections], ["c1", "c3"]
        )
        with mock.patch.object(main_window, "PipelineWorker") as worker_cls:
            window._begin_pipeline(
                selections, PipelineOptions(out_dir=self.tmp)
            )
        worker_cls.return_value.start.assert_called_once_with()
        log = window._log_view.toPlainText()
        self.assertIn("Active only: skipped 1 inactive channel.", log)
        self.assertIn("Starting pipeline: 2 channel(s)", log)

    def test_fetch_unloaded_selections_skips_inactive_when_active_only(
        self,
    ) -> None:
        window = self._window()
        project = Project(id="p1", name="Alpha Project")
        site = Site(id="s1", title="Site One", project_id="p1")
        client = mock.MagicMock()
        client.list_sites.return_value = [site]
        client.list_channels.return_value = self._channels()
        window._client = client
        window._dataflow_base_url = "https://df.example"

        by_project = window._fetch_unloaded_selections(
            [], [project], [], None, True
        )
        self.assertEqual(
            [s.channel_id for s in by_project], ["c1", "c3"]
        )
        unfiltered = window._fetch_unloaded_selections(
            [], [], [(site, project)], None, False
        )
        self.assertEqual(
            [s.channel_id for s in unfiltered], ["c1", "c2", "c3"]
        )
        by_site = window._fetch_unloaded_selections(
            [], [], [(site, project)], None, True
        )
        self.assertEqual([s.channel_id for s in by_site], ["c1", "c3"])

    def test_active_only_is_restored_and_saved_with_ui_state(self) -> None:
        state = main_window.UiState(active_only=True)
        with mock.patch.object(
            main_window, "load_ui_state", return_value=state
        ):
            window = self._window()
        self.assertTrue(window._active_only_button.isChecked())
        self.assertEqual(window._active_only_count.text(), "none hidden")
        self.assertEqual(
            window._tree_hint.text(), main_window.DEFAULT_TREE_HINT
        )
        captured: list = []
        with mock.patch.object(
            main_window, "save_ui_state", side_effect=captured.append
        ):
            window.show()
            window.close()
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0].active_only)

    def test_cli_active_only_overrides_only_remembered_off_state(self) -> None:
        with mock.patch.object(
            main_window, "load_ui_state", return_value=main_window.UiState()
        ):
            window = self._window(PipelineOptions(active_only=True))
        self.assertTrue(window._active_only_button.isChecked())

        remembered = main_window.UiState(active_only=True)
        with mock.patch.object(
            main_window, "load_ui_state", return_value=remembered
        ):
            kept = self._window(PipelineOptions())
        self.assertTrue(kept._active_only_button.isChecked())

    def test_options_action_buttons_leave_text_slack(self) -> None:
        window = self._window()
        for button in (
            window._reload_config_button,
            window._cache_button,
        ):
            self.assertGreaterEqual(
                button.minimumWidth(), button.sizeHint().width() + 12
            )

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
        self.assertIs(
            gui._information_with_actions, theme._information_with_actions
        )
        self.assertIs(gui._warning_with_actions, theme._warning_with_actions)
        self.assertIs(gui._load_stylesheet, theme._load_stylesheet)
        self.assertEqual(gui.run.__module__, "ui.gui")
        self.assertEqual(gui.AttrMapGetterWindow.__module__, "ui.main_window")
        self.assertEqual(gui.LoginDialog.__module__, "ui.login")
        self.assertEqual(gui._MainHeaderBand.__module__, "ui.widgets")
        self.assertEqual(gui.APP_VERSION, APP_VERSION)


    def test_indeterminate_tree_indicator_has_visible_style(self) -> None:
        root = Path(__file__).resolve().parent.parent
        style = (root / "style.qss").read_text(encoding="utf-8")
        self.assertIn("QTreeView::indicator:indeterminate {", style)
        self.assertIn("QCheckBox::indicator:indeterminate,", style)
        for name in ("dash.svg", "dash_muted.svg"):
            icon = root / "ui" / "icons" / name
            self.assertTrue(icon.exists())
            self.assertIn("fill=", icon.read_text(encoding="utf-8"))

        window = self._window()
        project_item, site_item, items = self._seed_channels(window)
        items["c1"].setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertEqual(site_item.checkState(0), Qt.PartiallyChecked)
        self.assertEqual(project_item.checkState(0), Qt.PartiallyChecked)

    def test_window_fits_small_screens_with_scrollable_grouped_options(
        self,
    ) -> None:
        window = self._window()
        window.show()
        self.addCleanup(window.hide)
        self.assertEqual(window.minimumSize().width(), 960)
        self.assertEqual(window.minimumSize().height(), 640)
        self.assertLessEqual(window.minimumSizeHint().height(), 640)
        window.resize(1024, 640)
        self.app.processEvents()
        self.assertEqual((window.width(), window.height()), (1024, 640))

        scroll = window.findChild(QScrollArea, "optionsScroll")
        self.assertIsNotNone(scroll)
        self.assertTrue(scroll.widgetResizable())

        groups = [
            label.text()
            for label in window.findChildren(gui.QLabel, "optionGroupLabel")
        ]
        self.assertEqual(groups, ["RUN", "RULEBOX", "OUTPUT"])
        labels = window.findChildren(gui.QLabel, "sectionLabel")
        self.assertEqual(len(labels), 2)
        for label in labels:
            self.assertGreaterEqual(
                label.minimumWidth(), label.sizeHint().width()
            )

        self.assertEqual(
            window._rulebox_inter_check.text(),
            "Include intermediate-stage ruleboxes (slower)",
        )
        self.assertEqual(
            window._rulebox_check.text(),
            "Include export-stage ruleboxes (adds Ruleboxes sheet)",
        )
        self.assertNotIn("slower", window._rulebox_check.text().lower())
        self.assertIn("export-stage", window._rulebox_check.toolTip().lower())
        self.assertNotIn(
            "also fetch", window._rulebox_inter_check.toolTip().lower()
        )
        self.assertIn(
            "requires export-stage", window._rulebox_inter_check.toolTip().lower()
        )
        self.assertTrue(window._reload_config_button.property("secondary"))
        self.assertTrue(window._cache_button.property("secondary"))

    def test_rulebox_stage_and_attr_options_share_left_edge(self) -> None:
        window = self._window()
        window.show()
        self.addCleanup(window.hide)
        self.app.processEvents()
        x_export = window._rulebox_check.mapTo(window, QPoint(0, 0)).x()
        self.assertEqual(
            window._rulebox_inter_check.mapTo(window, QPoint(0, 0)).x(),
            x_export,
        )
        self.assertEqual(
            window._rulebox_attrs_label.mapTo(window, QPoint(0, 0)).x(),
            x_export,
        )

    def test_window_fits_960_width_with_elided_header_labels(self) -> None:
        window = self._window()
        window.show()
        self.addCleanup(window.hide)
        window.resize(960, 640)
        self.app.processEvents()
        self.assertEqual((window.width(), window.height()), (960, 640))
        header = window._session_badge.parentWidget()
        self.assertLessEqual(header.minimumSizeHint().width(), 960)
        for widget in (
            window._login_button,
            window._session_badge,
            window._start_button,
            window._cancel_button,
        ):
            right = widget.mapTo(window, QPoint(0, 0)).x() + widget.width()
            self.assertLessEqual(right, window.width())
            self.assertGreater(widget.width(), 0)
        for name in ("headerKicker", "titleLabel", "subtitleLabel"):
            label = window.findChild(gui.QLabel, name)
            self.assertIsInstance(label, main_window._ElidedLabel)
            self.assertTrue(label.full_text())
            self.assertLessEqual(label.width(), 960)

    def test_session_badge_and_start_reason_expose_blocking_state(self) -> None:
        window = self._window()
        self.assertEqual(window._login_button.text(), "Sign in")
        self.assertIn("Not signed in", window._session_badge.text())
        self.assertFalse(bool(window._session_badge.property("signedIn")))
        self.assertTrue(window._start_reason.isHidden())

        window._client = object()
        window._refresh_start_enabled()
        self.assertFalse(window._start_button.isEnabled())
        self.assertEqual(
            window._start_button.toolTip(), "Sign in to Productsup first."
        )
        self.assertTrue(window._start_reason.isHidden())

        window._session_ok = True
        window._refresh_login_button()
        window._refresh_start_enabled()
        self.assertEqual(window._session_badge.text(), "● Signed in")
        self.assertTrue(bool(window._session_badge.property("signedIn")))
        self.assertFalse(window._start_button.isEnabled())
        self.assertEqual(window._start_reason.text(), "Select a channel")
        self.assertFalse(window._start_reason.isHidden())

        _project, _site, items = self._seed_channels(window)
        self.assertEqual(window._start_reason.text(), "Select a channel")
        items["c1"].setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertTrue(window._start_button.isEnabled())
        self.assertTrue(window._start_reason.isHidden())

        other = self._window()
        other._bootstrap_attempted = True
        other._projects_state = "error"
        other._projects_error = "config/credentials.json is missing"
        other._refresh_login_button()
        self.assertEqual(other._session_badge.text(), "Not connected")

    def test_starting_pipeline_shows_run_in_progress_reason(self) -> None:
        from tests import make_selection

        window = self._window()
        window._client = object()
        window._session_ok = True
        fake_worker = mock.MagicMock()
        fake_worker.isRunning.return_value = False
        opts = PipelineOptions(out_dir=self.tmp)
        with mock.patch.object(
            main_window, "PipelineWorker", return_value=fake_worker
        ):
            window._begin_pipeline([make_selection("500")], opts)
        try:
            self.assertFalse(window._start_button.isEnabled())
            self.assertEqual(window._start_reason.text(), "Run in progress")
            self.assertFalse(window._start_reason.isHidden())
            self.assertEqual(
                window._start_button.toolTip(),
                "A pipeline is already running.",
            )
            self.assertEqual(
                window._progress_label.text(), "0 / 1 channel"
            )
            fake_worker.start.assert_called_once()
        finally:
            window._on_worker_finished()

    def test_fetch_failure_and_empty_pipeline_recompute_start_state(
        self,
    ) -> None:
        window = self._window()
        window._fetching_worker = True
        with mock.patch.object(main_window, "_warning"):
            window._on_fetch_channels_failed("boom")
        self.assertFalse(window._fetching_worker)
        self.assertEqual(window._status_value.text(), "Fetch failed")
        self.assertFalse(window._start_button.isEnabled())
        self.assertTrue(window._start_reason.isHidden())

        window._client = object()
        window._session_ok = True
        window._refresh_start_enabled()
        self.assertEqual(window._start_reason.text(), "Select a channel")
        with mock.patch.object(main_window, "_information"):
            window._begin_pipeline([], PipelineOptions(out_dir=self.tmp))
        self.assertFalse(window._start_button.isEnabled())
        self.assertEqual(window._start_reason.text(), "Select a channel")
        self.assertFalse(window._cancel_button.isEnabled())

    def test_tree_empty_state_log_placeholder_and_idle_status(self) -> None:
        window = self._window()
        self.assertIs(
            window._tree_stack.currentWidget(), window._tree_empty_page
        )
        self.assertEqual(window._tree_empty_title.text(), "Not signed in")
        self.assertIn("Sign in", window._tree_empty_text.text())
        self.assertIsNone(
            window._tree_empty_page.findChild(QFrame, "treeEmptyIconTile")
        )
        self.assertEqual(window._tree_empty_text.width(), 360)
        self.assertTrue(window._log_view.placeholderText())
        self.assertTrue(window._progress_bar.isHidden())
        self.assertTrue(window._progress_label.isHidden())
        self.assertEqual(window._progress_label.text(), "")
        self.assertEqual(window._status_value.text(), "Idle")

        window._session_ok = True
        window._client = object()
        window._projects_state = "loading"
        window._update_tree_page()
        self.assertEqual(window._tree_empty_title.text(), "Loading projects…")
        window._projects_state = "loaded"
        window._update_tree_page()
        self.assertEqual(window._tree_empty_title.text(), "No projects yet")
        window._projects_state = "error"
        window._projects_error = "HTTP 500"
        window._update_tree_page()
        self.assertEqual(
            window._tree_empty_title.text(), "Could not load projects"
        )
        self.assertEqual(window._tree_empty_text.text(), "HTTP 500")

        window._session_ok = False
        window._projects_state = "loading"
        window._update_tree_page()
        self.assertEqual(window._tree_empty_title.text(), "Loading projects…")
        window._projects_state = "loaded"
        window._update_tree_page()
        self.assertEqual(window._tree_empty_title.text(), "No projects yet")

        window._on_projects_loaded([Project(id="p1", name="Alpha")])
        self.assertIs(window._tree_stack.currentWidget(), window._tree)

    def test_log_highlighter_copy_and_clear_actions(self) -> None:
        window = self._window()
        self.assertFalse(window._log_copy_button.isEnabled())
        self.assertFalse(window._log_clear_button.isEnabled())
        window._log("WARNING", "something odd")
        self.app.processEvents()
        self.assertTrue(window._log_copy_button.isEnabled())
        self.assertTrue(window._log_clear_button.isEnabled())
        text = window._log_view.toPlainText()
        self.assertIn("[WARNING]", text)

        block = window._log_view.document().firstBlock()
        colors = [
            fmt.format.foreground().color().name()
            for fmt in block.layout().formats()
        ]
        self.assertIn(main_window.LOG_TIMESTAMP_COLOR.lower(), colors)
        self.assertIn(main_window.LOG_LEVEL_COLORS["WARNING"].lower(), colors)

        QApplication.clipboard().clear()
        window._on_copy_log_clicked()
        self.assertEqual(QApplication.clipboard().text(), text)
        window._on_clear_log_clicked()
        self.app.processEvents()
        self.assertEqual(window._log_view.toPlainText(), "")
        self.assertFalse(window._log_copy_button.isEnabled())
        self.assertFalse(window._log_clear_button.isEnabled())

    def test_status_elapsed_and_failure_states(self) -> None:
        from tests import make_selection

        self.assertEqual(main_window._format_elapsed(45), "45s")
        self.assertEqual(main_window._format_elapsed(134), "2m 14s")
        self.assertEqual(main_window._format_elapsed(3720), "1h 02m")

        window = self._window()
        self.assertTrue(window._progress_label.isHidden())
        ok = ChannelResult(
            selection=make_selection("500", channel_name="Feed OK"),
            rows=[["Imp", "R", "Inter", "Main Source"]],
            has_export=False,
        )
        window._run_started_at = 866.0
        with mock.patch.object(
            main_window.time, "monotonic", return_value=1000.0
        ):
            window._on_succeeded([ok], [])
        self.assertEqual(window._status_value.text(), "Done · 2m 14s")
        self.assertEqual(window._status_value.property("status"), "done")
        self.assertEqual(window._progress_label.text(), "1 / 1 channel")

        reports = self.tmp / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        window._active_reports_dir = reports
        window._active_run_options = PipelineOptions(out_dir=self.tmp)
        failed = ChannelResult(
            selection=make_selection("501", channel_name="Bad"),
            error="ERROR: boom",
        )
        window._run_started_at = 866.0
        with mock.patch.object(
            main_window.time, "monotonic", return_value=1000.0
        ), mock.patch.object(
            main_window, "_information_with_actions", return_value=None
        ):
            window._on_succeeded([ok, failed], [reports / "r.xlsx"])
        self.assertEqual(
            window._status_value.text(), "Done · 1 failed · 2m 14s"
        )
        self.assertEqual(window._status_value.property("status"), "warning")

        failed2 = ChannelResult(
            selection=make_selection("502", channel_name="Bad 2"),
            error="ERROR: boom",
        )
        window._run_started_at = 866.0
        with mock.patch.object(
            main_window.time, "monotonic", return_value=1000.0
        ), mock.patch.object(
            main_window, "_warning_with_actions", return_value=None
        ):
            window._on_succeeded([failed, failed2], [])
        self.assertEqual(window._status_value.text(), "Failed · 2m 14s")
        self.assertEqual(window._status_value.property("status"), "error")
        window._progress_bar.setVisible(True)
        window._progress_label.setVisible(True)
        window._on_worker_finished()
        self.assertTrue(window._progress_bar.isHidden())
        self.assertTrue(window._progress_label.isHidden())

    def test_api_client_init_failure_badge_shows_actual_cause(self) -> None:
        window = self._window()
        creds = {
            "token": "t",
            "base_url": "https://api.example.test",
            "dataflow_base_url": "https://df.example.test",
        }
        with mock.patch.object(
            main_window, "load_credentials", return_value=creds
        ), mock.patch.object(
            main_window.pu_api,
            "PuApiClient",
            side_effect=ValueError("bad token"),
        ), mock.patch.object(main_window, "_warning") as warning:
            self._real_bootstrap(window)
        self.assertEqual(window._session_badge.text(), "Not connected")
        self.assertIn("API client init failed", window._session_badge.toolTip())
        self.assertIn("bad token", window._session_badge.toolTip())
        self.assertEqual(window._tree_empty_title.text(), "Not connected")
        self.assertIn("API client init failed", window._tree_empty_text.text())
        self.assertFalse(window._start_button.isEnabled())
        self.assertIn(
            "API client init failed", window._start_button.toolTip()
        )
        self.assertNotIn(
            "Credentials are not ready", window._start_button.toolTip()
        )
        warning.assert_not_called()

    def test_login_brand_meta_uses_compact_version_copy(self) -> None:
        _worker, dialog = self._login_dialog()
        meta = next(
            label
            for label in dialog._brand.findChildren(gui.QLabel)
            if label.objectName() == "loginBrandMeta"
        )
        self.assertEqual(
            meta.text(), f"{gui.APP_TITLE} · {gui.APP_VERSION}"
        )
        self.assertNotIn("  /  ", meta.text())
        self.assertLess(
            len(meta.text()),
            len(f"{gui.APP_TITLE}  /  {gui.APP_VERSION}"),
        )

    def test_progress_labels_pluralize_single_channel_and_feed(self) -> None:
        from tests import make_selection

        window = self._window()
        window._on_progress(
            1, 1, make_selection("500", channel_name="Feed"), "cached"
        )
        self.assertEqual(window._progress_label.text(), "1 / 1 channel")
        window._on_progress(
            2, 5, make_selection("500", channel_name="Feed"), "cached"
        )
        self.assertEqual(window._progress_label.text(), "2 / 5 channels")
        window._on_rulebox_progress(1, 1, 1, 1, "")
        self.assertEqual(
            window._progress_label.text(),
            "1 / 1 feed · 1 / 1 request",
        )
        window._on_rulebox_progress(2, 60, 3, 10, "")
        self.assertEqual(
            window._progress_label.text(),
            "2 / 60 feeds · 3 / 10 requests",
        )

    def test_search_no_match_shortcuts_and_copy_consistency(self) -> None:
        window = self._window()
        self.assertTrue(window._search_edit.isClearButtonEnabled())
        self.assertEqual(
            window._search_edit.accessibleName(), "Filter channels"
        )
        placeholder = window._search_edit.placeholderText()
        self.assertIn("loaded", placeholder.lower())
        self.assertNotIn("...", placeholder)
        for button in window.findChildren(QPushButton):
            self.assertNotIn(" ...", button.text())
        self.assertEqual(window._cache_button.text(), "Caches…")

        keys = {shortcut.key().toString() for shortcut in window._shortcuts}
        self.assertEqual(
            keys, {"Ctrl+F", "Ctrl+Return", "Ctrl+Enter", "Esc", "Ctrl+L"}
        )
        with mock.patch.object(window, "_on_start_clicked") as start:
            window._shortcut_start_pipeline()
            start.assert_not_called()
        window._start_button.setEnabled(True)
        with mock.patch.object(window, "_on_start_clicked") as start:
            window._shortcut_start_pipeline()
            start.assert_called_once()
        window._cancel_button.setEnabled(True)
        with mock.patch.object(window, "_on_cancel_clicked") as cancel:
            window._shortcut_cancel_pipeline()
            cancel.assert_called_once()

        _project, _site, items = self._seed_channels(window)
        window._search_edit.setText("zzz")
        window._flush_search()
        self.app.processEvents()
        self.assertIs(
            window._tree_stack.currentWidget(), window._tree_empty_page
        )
        self.assertIn("No loaded nodes match", window._tree_empty_title.text())
        self.assertIn("zzz", window._tree_empty_title.text())
        window._search_edit.setText("main")
        window._flush_search()
        self.app.processEvents()
        self.assertIs(window._tree_stack.currentWidget(), window._tree)
        self.assertFalse(items["c1"].isHidden())

        _worker, dialog = self._login_dialog()
        self.assertEqual(dialog.windowTitle(), "Sign in to Productsup")
        self.assertEqual(dialog._heading.text(), "Sign in to Productsup")
        self.assertEqual(dialog._primary_btn.text(), "Sign in")
        dialog.show_step(gui.pu_login.LoginStep(kind="username"))
        self.assertEqual(dialog._primary_btn.text(), "Sign in")
        self.assertEqual(dialog._eyebrow.text(), "SIGN IN")

    def test_selection_count_tracks_checks_and_active_only(self) -> None:
        window = self._window()
        self.assertEqual(window._selection_count.text(), "0 selected")
        self.assertFalse(bool(window._selection_count.property("active")))
        _project, site_item, items = self._seed_channels(window)

        items["c1"].setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertEqual(window._selection_count.text(), "1 selected")
        self.assertTrue(bool(window._selection_count.property("active")))
        self.assertEqual(site_item.checkState(0), Qt.PartiallyChecked)

        items["c2"].setCheckState(0, Qt.Checked)
        items["c3"].setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertEqual(window._selection_count.text(), "3 selected")
        self.assertEqual(site_item.checkState(0), Qt.Checked)

        window._active_only_button.setChecked(True)
        self.app.processEvents()
        self.assertEqual(window._selection_count.text(), "2 selected")
        self.assertIn("ACTIVE ONLY", window._selection_count.toolTip())
        self.assertIn("1 checked inactive", window._selection_count.toolTip())

        window._active_only_button.setChecked(False)
        site_item.setCheckState(0, Qt.Unchecked)
        self.app.processEvents()
        self.assertEqual(window._selection_count.text(), "0 selected")
        self.assertFalse(bool(window._selection_count.property("active")))

        site_item.setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertEqual(window._selection_count.text(), "3 selected")

    def test_selection_count_reports_checked_unloaded_containers(self) -> None:
        window = self._window()
        window._client = object()
        window._session_ok = True
        window._on_projects_loaded([Project(id="p1", name="Alpha")])
        project_item = window._tree.topLevelItem(0)
        project_item.setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertEqual(
            window._selection_count.text(), "0 selected + 1 unloaded"
        )
        self.assertTrue(bool(window._selection_count.property("active")))
        self.assertIn(
            "unloaded", window._selection_count.toolTip().lower()
        )
        self.assertTrue(window._start_button.isEnabled())

    def test_populate_sites_reapplies_active_search_filter(self) -> None:
        window = self._window()
        project = Project(id="p1", name="Alpha Project")
        window._on_projects_loaded([project])
        project_item = window._tree.topLevelItem(0)
        window._search_edit.setText("Site One")
        window._flush_search()
        self.app.processEvents()
        self.assertIs(
            window._tree_stack.currentWidget(), window._tree_empty_page
        )
        self.assertIn("No loaded nodes match", window._tree_empty_title.text())

        site = Site(id="s1", title="Site One", project_id="p1")
        window._populate_sites(project_item, project, [site])
        self.app.processEvents()
        site_item = project_item.child(0)
        self.assertFalse(project_item.isHidden())
        self.assertFalse(site_item.isHidden())
        self.assertIs(window._tree_stack.currentWidget(), window._tree)

    def test_child_load_failure_reapplies_filter_and_pending_state(
        self,
    ) -> None:
        window = self._window()
        window._client = object()
        window._session_ok = True
        window._refresh_login_button()
        window._on_projects_loaded([Project(id="p1", name="Alpha Project")])
        project_item = window._tree.topLevelItem(0)
        project_item.setCheckState(0, Qt.Checked)
        self.assertTrue(window._start_button.isEnabled())
        self.assertEqual(
            window._selection_count.text(), "0 selected + 1 unloaded"
        )

        window._search_edit.setText("Error")
        window._flush_search()
        self.app.processEvents()
        self.assertIs(
            window._tree_stack.currentWidget(), window._tree_empty_page
        )

        window._on_child_load_failed(project_item, "boom")
        self.app.processEvents()
        error_item = project_item.child(0)
        self.assertEqual(error_item.text(0), "Error: boom")
        self.assertFalse(error_item.isHidden())
        self.assertFalse(project_item.isHidden())
        self.assertIs(window._tree_stack.currentWidget(), window._tree)
        self.assertEqual(window._selection_count.text(), "0 selected")
        self.assertFalse(window._start_button.isEnabled())
        self.assertEqual(window._start_reason.text(), "Select a channel")
        self.assertFalse(window._start_reason.isHidden())

    def test_start_disabled_when_only_checked_channels_are_excluded(
        self,
    ) -> None:
        window = self._window()
        window._client = object()
        window._session_ok = True
        window._refresh_login_button()
        project = Project(id="p1", name="Alpha Project")
        site = Site(id="s1", title="Site One", project_id="p1")
        window._on_projects_loaded([project])
        project_item = window._tree.topLevelItem(0)
        window._populate_sites(project_item, project, [site])
        site_item = project_item.child(0)
        inactive = Channel(
            id="c9",
            name="Legacy feed",
            site_id="s1",
            site_name="Site One",
            project_id="p1",
            project_name="Alpha Project",
            url="https://example.test/legacy.xml",
            fmt="xml",
            active=False,
        )
        window._populate_channels(site_item, site, [inactive])
        site_item.setCheckState(0, Qt.Checked)
        self.app.processEvents()
        self.assertTrue(window._start_button.isEnabled())
        self.assertEqual(window._selection_count.text(), "1 selected")

        window._active_only_button.setChecked(True)
        self.app.processEvents()
        self.assertEqual(window._selection_count.text(), "0 selected")
        self.assertFalse(bool(window._selection_count.property("active")))
        self.assertIn("ACTIVE ONLY", window._selection_count.toolTip())
        self.assertFalse(window._start_button.isEnabled())
        self.assertEqual(window._start_reason.text(), "Select a channel")
        self.assertFalse(window._start_reason.isHidden())

    def test_login_success_while_not_connected_keeps_badge_consistent(
        self,
    ) -> None:
        window = self._window()
        window._bootstrap_attempted = True
        window._set_projects_state(
            "error", "config/credentials.json is missing or invalid."
        )
        window._refresh_login_button()
        self.assertEqual(window._session_badge.text(), "Not connected")

        with mock.patch.object(main_window, "_information") as info:
            window._on_login_finished(
                {
                    "auth_file": "pu_auth.json",
                    "email": "user@example.test",
                    "cookies": ["sid"],
                    "message": "",
                }
            )
            self.app.processEvents()
        self.assertTrue(window._session_ok)
        self.assertIsNone(window._client)
        self.assertEqual(window._session_badge.text(), "Not connected")
        self.assertFalse(bool(window._session_badge.property("signedIn")))
        self.assertIn("credentials", window._session_badge.toolTip())
        self.assertEqual(window._tree_empty_title.text(), "Not connected")
        self.assertEqual(window._status_value.text(), "Not connected")
        self.assertEqual(window._status_value.property("status"), "error")
        self.assertIn(
            "API client is not ready", window._log_view.toPlainText()
        )
        summary = info.call_args.args[2]
        self.assertIn("not ready", summary.lower())

    def test_reload_config_recovered_client_refreshes_badge(self) -> None:
        import copy

        old = main_window.pu_settings.load_settings()
        new = copy.deepcopy(old)
        new["hosts"]["api_base_url"] = "https://api.example.test"
        window = self._window()
        window._bootstrap_attempted = True
        window._set_projects_state(
            "error", "config/credentials.json is missing"
        )
        window._refresh_login_button()
        self.assertEqual(window._session_badge.text(), "Not connected")
        creds = {
            "token": "new-token",
            "base_url": "https://api.example.test",
            "dataflow_base_url": old["hosts"]["dataflow_base_url"],
        }
        with mock.patch.object(
            main_window.pu_settings, "snapshot_settings", return_value=old
        ), mock.patch.object(
            main_window.pu_settings, "reload_settings", return_value=new
        ), mock.patch.object(
            main_window, "load_credentials", return_value=creds
        ), mock.patch.object(
            window, "_load_projects"
        ) as load_projects, mock.patch.object(
            main_window, "_information"
        ):
            window._on_reload_config_clicked()
        load_projects.assert_called_once_with()
        self.assertIsNotNone(window._client)
        self.assertEqual(window._session_badge.text(), "○ Not signed in")
        self.assertNotIn("missing", window._session_badge.toolTip())

    def test_cancel_status_survives_later_pipeline_stages(self) -> None:
        window = self._window()
        window._client = object()
        window._session_ok = True
        window._worker = mock.MagicMock()
        window._cancel_button.setEnabled(True)
        window._on_cancel_clicked()
        self.assertEqual(window._status_value.text(), "Cancelling…")

        window._on_stage(main_window.STAGE_PARSING)
        window._on_stage(main_window.STAGE_WRITING)
        self.assertEqual(window._status_value.text(), "Cancelling…")
        self.assertEqual(window._status_value.property("status"), "running")

        window._on_worker_finished()
        self.assertFalse(window._cancel_requested)
        window._on_stage(main_window.STAGE_PARSING)
        self.assertEqual(window._status_value.text(), "Parsing HTML")

    def test_login_success_during_pipeline_keeps_running_status(self) -> None:
        window = self._window()
        window._client = object()
        window._worker = mock.MagicMock()
        window._set_status_value("Rulebox", "running")
        with mock.patch.object(
            window, "_load_projects"
        ), mock.patch.object(main_window, "_information"):
            window._on_login_finished(
                {
                    "auth_file": "pu_auth.json",
                    "email": "user@example.test",
                    "cookies": ["sid"],
                    "message": "",
                }
            )
            self.app.processEvents()
        self.assertTrue(window._session_ok)
        self.assertEqual(window._status_value.text(), "Rulebox")
        self.assertEqual(window._status_value.property("status"), "running")
        self.assertEqual(window._session_badge.text(), "● Signed in")

    def test_stylesheet_font_floor_and_ui_tokens(self) -> None:
        style = (
            Path(__file__).resolve().parent.parent / "style.qss"
        ).read_text(encoding="utf-8")
        sizes = [int(value) for value in re.findall(r"font-size:\s*(\d+)px", style)]
        self.assertTrue(sizes)
        self.assertGreaterEqual(min(sizes), 11)
        squashed = re.sub(r"\s+", " ", style)
        for token in (
            "QTreeView::indicator:indeterminate {",
            "#mainHeader QLabel#sessionBadge {",
            "#mainHeader QLabel#startReason {",
            "QScrollArea#optionsScroll {",
            "QLabel#optionGroupLabel {",
            "QLabel#selectionCount {",
            "QLabel#selectionCount[active=\"true\"] {",
            "QWidget#treeEmptyState {",
            "#statusValue[status=\"warning\"] {",
            "placeholder-text-color: #9C9589;",
        ):
            self.assertIn(token, style)
        self.assertIn(
            "QPushButton#scopeSwitch { background-color: #F6F1E8; "
            "color: #4C473F; border: 2px solid #CFC8BD;",
            squashed,
        )
        self.assertEqual(
            len(
                re.findall(
                    r"placeholder-text-color:\s*#6E685F",
                    style,
                    flags=re.IGNORECASE,
                )
            ),
            2,
        )


@unittest.skipUnless(HAS_GUI, "PySide6 / offscreen GUI not available")
class CacheDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        gui._load_stylesheet(cls.app)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_cache_gui_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )
        self.out_dir = self.tmp / "output"

    def _write(self, relative: str, content: str = "x") -> Path:
        path = self.out_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _dialog(self, **kwargs):
        from ui.cache_dialog import CacheManagerDialog

        dialog = CacheManagerDialog(None, self.out_dir, **kwargs)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_dialog_lists_stats_and_clears_selected(self) -> None:
        from ui import cache_dialog

        self._write("html/a.txt", "1234")
        self._write("html/b.txt", "56")
        self._write("cache/twig/export/1.json", "{}")
        self._write("cache/rulebox/export/1.json", "{}")
        self._write("reports/keep.xlsx", "r")
        cleared: list[str] = []
        dialog = self._dialog(on_cleared=cleared.append)
        self.assertEqual(dialog._file_labels["html"].text(), "2")
        self.assertEqual(dialog._size_labels["html"].text(), "6 B")
        self.assertEqual(dialog._file_labels["twig"].text(), "1")
        self.assertEqual(dialog._file_labels["rulebox"].text(), "1")
        self.assertIn("4 file(s)", dialog._summary_label.text())
        self.assertEqual(dialog.selected_keys(), ["html", "twig", "rulebox"])

        dialog._checks["twig"].setChecked(False)
        self.assertEqual(dialog.selected_keys(), ["html", "rulebox"])
        with mock.patch.object(
            cache_dialog, "_question", return_value=QMessageBox.Yes
        ) as question, mock.patch.object(cache_dialog, "_warning") as warn:
            dialog._on_clear_clicked()
        prompt = question.call_args.args[2]
        self.assertIn("Overview HTML", prompt)
        self.assertNotIn("Twig cache", prompt)
        self.assertFalse((self.out_dir / "html" / "a.txt").exists())
        self.assertFalse(
            (self.out_dir / "cache" / "rulebox" / "export" / "1.json").exists()
        )
        self.assertTrue(
            (self.out_dir / "cache" / "twig" / "export" / "1.json").exists()
        )
        self.assertTrue(
            (self.out_dir / "reports" / "keep.xlsx").exists()
        )
        status = dialog._status_label.text()
        self.assertIn("Cleared 3 file(s) (8 B)", status)
        self.assertEqual(cleared, [status])
        self.assertIn("Total: 1 file(s)", dialog._summary_label.text())
        self.assertEqual(dialog._file_labels["html"].text(), "0")
        self.assertEqual(dialog._file_labels["twig"].text(), "1")
        self.assertFalse(dialog._status_label.isHidden())
        warn.assert_not_called()

    def test_dialog_cancel_confirmation_keeps_files(self) -> None:
        from ui import cache_dialog

        self._write("html/a.txt", "data")
        dialog = self._dialog()
        with mock.patch.object(
            cache_dialog, "_question", return_value=QMessageBox.No
        ):
            dialog._on_clear_clicked()
        self.assertTrue((self.out_dir / "html" / "a.txt").exists())
        self.assertTrue(dialog._status_label.isHidden())
        self.assertEqual(dialog._file_labels["html"].text(), "1")

    def test_dialog_busy_disables_clear_and_blocks_action(self) -> None:
        from ui import cache_dialog

        self._write("html/a.txt", "data")
        busy = {"value": True}
        dialog = self._dialog(is_busy=lambda: busy["value"])
        self.assertFalse(dialog._clear_button.isEnabled())
        self.assertIn(
            "task is running", dialog._clear_button.toolTip().lower()
        )
        with mock.patch.object(cache_dialog, "_warning") as warn:
            dialog._on_clear_clicked()
        warn.assert_called_once()
        self.assertEqual(warn.call_args.args[1], "Cannot clear caches")
        self.assertTrue((self.out_dir / "html" / "a.txt").exists())

        busy["value"] = False
        dialog.refresh_stats()
        self.assertTrue(dialog._clear_button.isEnabled())
        for check in dialog._checks.values():
            check.setChecked(False)
        self.assertFalse(dialog._clear_button.isEnabled())
        self.assertIn(
            "select at least one", dialog._clear_button.toolTip().lower()
        )

    def test_dialog_open_folder_warns_when_missing(self) -> None:
        from ui import cache_dialog
        from ui.cache_dialog import CacheManagerDialog

        dialog = CacheManagerDialog(None, self.tmp / "missing")
        self.addCleanup(dialog.deleteLater)
        with mock.patch.object(cache_dialog, "_warning") as warn:
            dialog._on_open_folder_clicked()
        self.assertEqual(warn.call_args.args[1], "Output folder not found")

    def test_dialog_sizes_buttons_to_fit_labels(self) -> None:
        dialog = self._dialog()
        dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        dialog.show()
        QTest.qWait(50)
        self.app.processEvents()
        self.assertGreaterEqual(
            dialog.width(), dialog.minimumSizeHint().width()
        )
        self.assertGreaterEqual(dialog.minimumWidth(), 620)
        for button in (
            dialog._refresh_button,
            dialog._open_button,
            dialog._clear_button,
            dialog._close_button,
        ):
            self.assertGreaterEqual(button.width(), button.sizeHint().width())
        self.assertGreaterEqual(
            dialog._clear_button.width(),
            dialog._clear_button.sizeHint().width() + 16,
        )
        dialog.close()

    def test_dialog_clear_reports_partial_errors(self) -> None:
        from core.cache import ClearResult
        from ui import cache_dialog

        self._write("html/a.txt", "data")
        dialog = self._dialog()
        failing = ClearResult(
            key="html",
            label="Overview HTML",
            path=self.out_dir / "html",
            files=0,
            bytes=0,
            errors=["a.txt: locked"],
        )
        with mock.patch.object(
            cache_dialog, "_question", return_value=QMessageBox.Yes
        ), mock.patch.object(
            cache_dialog, "_warning"
        ) as warn, mock.patch.object(
            cache_dialog, "clear_caches", return_value=[failing]
        ):
            dialog._on_clear_clicked()
        self.assertEqual(
            warn.call_args.args[1], "Some cache files could not be removed"
        )
        self.assertIn("a.txt: locked", warn.call_args.args[2])
        self.assertIn(
            "1 item(s) could not be removed", dialog._status_label.text()
        )
        self.assertIn("Nothing to clear", dialog._status_label.text())


if __name__ == "__main__":
    unittest.main()
