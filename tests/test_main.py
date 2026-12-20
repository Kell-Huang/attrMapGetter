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
        self.assertFalse(args.active_only)
        self.assertFalse(args.rulebox)
        self.assertFalse(args.rulebox_intermediate)
        self.assertEqual(args.rulebox_attrs, "")
        self.assertIsNone(args.rulebox_attr_match)

    def test_refresh_help_names_all_caches(self) -> None:
        text = " ".join(
            app_main._build_parser().format_help().split()
        ).lower()
        self.assertIn("refresh all caches", text)
        for word in ("html", "twig", "rulebox"):
            self.assertIn(word, text)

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

    def test_active_only_flag_is_passed_to_options(self) -> None:
        with mock.patch.object(ui_cli, "run", return_value=0) as run:
            rc = app_main.main(["--ui", "cli", "--active-only"])
        self.assertEqual(rc, 0)
        self.assertTrue(run.call_args.args[0].active_only)

    def test_active_only_defaults_off(self) -> None:
        with mock.patch.object(ui_cli, "run", return_value=0) as run:
            rc = app_main.main(["--ui", "cli"])
        self.assertEqual(rc, 0)
        self.assertFalse(run.call_args.args[0].active_only)

    def test_active_only_help_mentions_active_channels(self) -> None:
        text = " ".join(
            app_main._build_parser().format_help().split()
        ).lower()
        self.assertIn("active channels", text)
        self.assertIn("inactive", text)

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


class CliActiveOnlyTests(unittest.TestCase):
    @staticmethod
    def _channels():
        from core.models import Channel

        def make(cid: str, name: str, active: bool):
            return Channel(
                id=cid,
                name=name,
                site_id="s1",
                site_name="Site One",
                project_id="p1",
                project_name="Proj One",
                url="https://example.test/feed.csv",
                fmt="csv",
                active=active,
            )

        return [
            make("c1", "Main feed", True),
            make("c2", "Legacy XML", False),
            make("c3", "Promo feed", True),
        ]

    @staticmethod
    def _site_project():
        from core.models import Project, Site

        return (
            Site(id="s1", title="Site One", project_id="p1"),
            Project(id="p1", name="Proj One"),
        )

    def test_pick_channels_active_only_filters_list(self) -> None:
        client = mock.MagicMock()
        client.list_channels.return_value = self._channels()
        site, project = self._site_project()
        out = io.StringIO()
        with mock.patch.object(
            ui_cli, "_ask_indices", return_value=[1, 2]
        ) as ask, contextlib.redirect_stdout(out):
            picked = ui_cli._pick_channels(
                client, site, project, active_only=True
            )
        self.assertEqual([c.id for c in picked], ["c1", "c3"])
        self.assertEqual(ask.call_args.args[1], 2)
        text = out.getvalue()
        self.assertIn("Main feed", text)
        self.assertIn("Promo feed", text)
        self.assertNotIn("Legacy XML", text)

    def test_pick_channels_without_filter_keeps_inactive(self) -> None:
        client = mock.MagicMock()
        client.list_channels.return_value = self._channels()
        site, project = self._site_project()
        out = io.StringIO()
        with mock.patch.object(
            ui_cli, "_ask_indices", return_value=[1, 2, 3]
        ) as ask, contextlib.redirect_stdout(out):
            picked = ui_cli._pick_channels(client, site, project)
        self.assertEqual([c.id for c in picked], ["c1", "c2", "c3"])
        self.assertEqual(ask.call_args.args[1], 3)
        self.assertIn("[inactive] Legacy XML", out.getvalue())

    def test_pick_channels_active_only_all_inactive(self) -> None:
        from core.models import Channel

        client = mock.MagicMock()
        client.list_channels.return_value = [
            Channel(
                id="c2",
                name="Legacy XML",
                site_id="s1",
                site_name="Site One",
                project_id="p1",
                project_name="Proj One",
                url="",
                fmt="xml",
                active=False,
            )
        ]
        site, project = self._site_project()
        out = io.StringIO()
        with mock.patch.object(ui_cli, "_ask_indices") as ask, contextlib.redirect_stdout(
            out
        ):
            picked = ui_cli._pick_channels(
                client, site, project, active_only=True
            )
        self.assertEqual(picked, [])
        ask.assert_not_called()
        self.assertIn("No active channels in this site.", out.getvalue())

    def test_collect_selections_forwards_active_only(self) -> None:
        client = mock.MagicMock()
        site, project = self._site_project()
        with mock.patch.object(
            ui_cli, "_pick_projects", return_value=[project]
        ), mock.patch.object(
            ui_cli, "_pick_sites", return_value=[site]
        ), mock.patch.object(
            ui_cli, "_pick_channels", return_value=[]
        ) as pick:
            result = ui_cli._collect_selections(
                client, "https://df.example", active_only=True
            )
        self.assertEqual(result, [])
        pick.assert_called_once_with(
            client, site, project, active_only=True
        )

    def test_run_passes_active_only_to_selection(self) -> None:
        from core.models import PipelineOptions

        creds = {
            "token": "tok",
            "base_url": "https://api.example",
            "dataflow_base_url": "https://df.example",
        }
        with mock.patch.object(
            ui_cli, "load_credentials", return_value=creds
        ), mock.patch.object(
            ui_cli.pu_api, "PuApiClient"
        ), mock.patch.object(
            ui_cli.pu_session,
            "session_remaining_minutes",
            return_value=None,
        ), mock.patch.object(
            ui_cli, "_collect_selections", return_value=[]
        ) as collect, contextlib.redirect_stdout(io.StringIO()):
            rc = ui_cli.run(PipelineOptions(active_only=True))
        self.assertEqual(rc, 1)
        self.assertTrue(collect.call_args.kwargs.get("active_only"))


class CliSessionNoticeTests(unittest.TestCase):
    def _run(self, remaining: int | None) -> tuple[int, str]:
        creds = {
            "token": "tok",
            "base_url": "https://api.example",
            "dataflow_base_url": "https://df.example",
        }
        out = io.StringIO()
        with mock.patch.object(
            ui_cli, "load_credentials", return_value=creds
        ), mock.patch.object(
            ui_cli.pu_api, "PuApiClient"
        ), mock.patch.object(
            ui_cli.pu_session,
            "session_remaining_minutes",
            return_value=remaining,
        ), mock.patch.object(
            ui_cli, "_collect_selections", return_value=[]
        ), contextlib.redirect_stdout(out):
            rc = ui_cli.run()
        return rc, out.getvalue()

    def test_healthy_session_prints_remaining_minutes(self) -> None:
        rc, text = self._run(161)
        self.assertEqual(rc, 1)
        self.assertIn(
            "[INFO] Dataflow session cookie expires in 2h 41m.", text
        )

    def test_expired_session_prints_warning(self) -> None:
        rc, text = self._run(-10)
        self.assertEqual(rc, 1)
        self.assertIn(
            "[WARN] Dataflow session cookie expired 10 min ago", text
        )
        self.assertIn("Re-login in the GUI first.", text)

    def test_expiring_soon_session_prints_warning(self) -> None:
        rc, text = self._run(5)
        self.assertEqual(rc, 1)
        self.assertIn(
            "[WARN] Dataflow session cookie expires in 5 min", text
        )
        self.assertIn("may expire during a long run", text)

    def test_no_expiry_information_prints_nothing(self) -> None:
        rc, text = self._run(None)
        self.assertEqual(rc, 1)
        self.assertNotIn("Dataflow session cookie", text)


if __name__ == "__main__":
    unittest.main()
