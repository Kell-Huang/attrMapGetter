from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import main as app_main
from core import settings
from ui import cli as ui_cli


class MainArgumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_main_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_parser_defaults(self) -> None:
        args = app_main._build_parser().parse_args([])
        self.assertEqual(args.ui, "gui")
        self.assertEqual(
            args.out, settings.resolve_path(settings.section("paths")["out_dir"])
        )
        self.assertFalse(args.refresh)
        self.assertFalse(args.no_site_folders)
        self.assertFalse(args.rulebox)
        self.assertFalse(args.rulebox_intermediate)
        self.assertEqual(args.rulebox_attrs, "")
        self.assertIsNone(args.rulebox_attr_match)

    def test_rulebox_attrs_without_rulebox_fails(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = app_main.main(["--rulebox-attrs", "a,b"])
        self.assertEqual(rc, 1)
        self.assertIn("--rulebox-attrs requires --rulebox", err.getvalue())

    def test_rulebox_attr_match_without_attrs_fails(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = app_main.main(["--rulebox", "--rulebox-attr-match", "broad"])
        self.assertEqual(rc, 1)
        self.assertIn("--rulebox-attr-match requires --rulebox-attrs", err.getvalue())

    def test_cli_options_are_passed_to_pipeline_options(self) -> None:
        with mock.patch.object(ui_cli, "run", return_value=0) as run:
            rc = app_main.main(
                [
                    "--ui",
                    "cli",
                    "--rulebox",
                    "--rulebox-attrs",
                    "a, b",
                    "--refresh",
                    "--out",
                    str(self.tmp),
                ]
            )
        self.assertEqual(rc, 0)
        opts = run.call_args.args[0]
        self.assertEqual(opts.rulebox_stages, ("export",))
        self.assertEqual(opts.rulebox_attrs, ("a", "b"))
        self.assertEqual(opts.rulebox_attr_match, "exact")
        self.assertTrue(opts.refresh)
        self.assertTrue(opts.group_by_site)
        self.assertEqual(opts.out_dir, self.tmp)

    def test_no_site_folders_flag_disables_grouping(self) -> None:
        with mock.patch.object(ui_cli, "run", return_value=0) as run:
            rc = app_main.main(["--ui", "cli", "--no-site-folders"])
        self.assertEqual(rc, 0)
        self.assertFalse(run.call_args.args[0].group_by_site)

    def test_group_by_site_setting_is_used_without_flag(self) -> None:
        real_section = settings.section

        def fake_section(name):
            data = real_section(name)
            if name == "report":
                data = dict(data)
                data["group_by_site"] = False
            return data

        with mock.patch.object(settings, "section", side_effect=fake_section):
            with mock.patch.object(ui_cli, "run", return_value=0) as run:
                rc = app_main.main(["--ui", "cli"])
        self.assertEqual(rc, 0)
        self.assertFalse(run.call_args.args[0].group_by_site)

    def test_cli_broad_attr_match_passed_through(self) -> None:
        with mock.patch.object(ui_cli, "run", return_value=0) as run:
            rc = app_main.main(
                [
                    "--ui",
                    "cli",
                    "--rulebox",
                    "--rulebox-attrs",
                    "attr",
                    "--rulebox-attr-match",
                    "broad",
                ]
            )
        self.assertEqual(rc, 0)
        opts = run.call_args.args[0]
        self.assertEqual(opts.rulebox_attr_match, "broad")

    def test_intermediate_warns_and_enables_both_stages(self) -> None:
        err = io.StringIO()
        with mock.patch.object(ui_cli, "run", return_value=0) as run:
            with contextlib.redirect_stderr(err):
                rc = app_main.main(["--ui", "cli", "--rulebox-intermediate"])
        self.assertEqual(rc, 0)
        self.assertIn("[WARN]", err.getvalue())
        self.assertIn("intermediate-stage", err.getvalue())
        opts = run.call_args.args[0]
        self.assertEqual(opts.rulebox_stages, ("export", "intermediate"))

    def test_cli_exit_code_propagated(self) -> None:
        with mock.patch.object(ui_cli, "run", return_value=2):
            self.assertEqual(app_main.main(["--ui", "cli"]), 2)

    def test_gui_run_receives_options(self) -> None:
        try:
            import PySide6  # noqa: F401
        except ImportError:
            self.skipTest("PySide6 not installed")
        with mock.patch("ui.gui.run", return_value=0) as gui_run:
            rc = app_main.main(["--rulebox", "--out", str(self.tmp)])
        self.assertEqual(rc, 0)
        opts = gui_run.call_args.args[0]
        self.assertEqual(opts.rulebox_stages, ("export",))
        self.assertEqual(opts.out_dir, self.tmp)

    def test_gui_import_error_helper(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            app_main._report_gui_import_error(
                ImportError("No module named 'PySide6'", name="PySide6")
            )
        self.assertIn("PySide6 is required for the GUI", err.getvalue())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            app_main._report_gui_import_error(
                ImportError("bad internal import", name="ui.gui")
            )
        self.assertIn("Failed to load the GUI", err.getvalue())


if __name__ == "__main__":
    unittest.main()
