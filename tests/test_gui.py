from __future__ import annotations

import os
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication, QMessageBox

    from ui import gui

    HAS_GUI = True
except Exception:  # noqa: BLE001
    HAS_GUI = False

from core.models import PipelineOptions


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
            gui, "_question", return_value=gui.QMessageBox.Yes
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
            gui, "_question", return_value=gui.QMessageBox.No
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
            gui, "_question", return_value=gui.QMessageBox.Yes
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


if __name__ == "__main__":
    unittest.main()
