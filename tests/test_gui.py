from __future__ import annotations

import os
import tempfile
import unittest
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

    def _window(self, opts: PipelineOptions | None = None):
        window = gui.AttrMapGetterWindow(opts)
        self.addCleanup(window.close)
        self.addCleanup(window.deleteLater)
        return window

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
            gui.QMessageBox, "question", return_value=gui.QMessageBox.Yes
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
            gui.QMessageBox, "question", return_value=gui.QMessageBox.No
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
            gui.QMessageBox, "question", return_value=gui.QMessageBox.Yes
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


if __name__ == "__main__":
    unittest.main()
