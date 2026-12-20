from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import fetcher, parser, pipeline, reporter
from core.models import ChannelResult, PipelineOptions
from tests import make_selection, write_text


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_pipeline_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_empty_selections_reports_done(self) -> None:
        stages: list[str] = []
        results, paths = pipeline.run(
            [],
            PipelineOptions(out_dir=self.tmp),
            on_stage=stages.append,
        )
        self.assertEqual(results, [])
        self.assertEqual(paths, [])
        self.assertEqual(stages, [pipeline.STAGE_DONE])

    def test_success_flow_parallel_rulebox_and_report_order(self) -> None:
        selections = [
            make_selection("1", channel_name="C1"),
            make_selection("2", channel_name="C2"),
        ]
        opts = PipelineOptions(
            out_dir=self.tmp,
            twig_enabled=False,
            rulebox_stages=("export",),
        )

        def fake_fetch(sels, options, **kwargs):
            out = {}
            for sel in sels:
                path = write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt", "html"
                )
                out[sel.channel_id] = path
            return out

        rulebox_calls: list[str] = []

        def fake_rulebox_many(
            batch, options, auth_file, cancel_event=None, progress=None
        ):
            rulebox_calls.extend(r.selection.channel_id for r in batch)
            fake_rulebox_many.progress = progress

        fake_rulebox_many.progress = None
        progress_cb = lambda *args: None  # noqa: E731
        paths_out = [self.tmp / "report.xlsx"]
        connections_sentinel = object()
        with mock.patch.object(fetcher, "fetch_many", side_effect=fake_fetch):
            with mock.patch.object(
                parser,
                "parse_page",
                return_value=parser.ParsedPage(
                    [["Imp", "Rule", "Inter", "Main Source"]],
                    False,
                    connections_sentinel,
                ),
            ):
                with mock.patch.object(
                    pipeline.rulebox,
                    "apply_many",
                    side_effect=fake_rulebox_many,
                ) as rulebox_apply:
                    with mock.patch.object(
                        reporter, "write_reports", return_value=paths_out
                    ) as write:
                        results, paths = pipeline.run(
                            selections,
                            opts,
                            on_rulebox_progress=progress_cb,
                        )

        self.assertEqual([r.selection.channel_id for r in results], ["1", "2"])
        self.assertTrue(all(r.succeeded for r in results))
        self.assertTrue(
            all(r.connections is connections_sentinel for r in results)
        )
        self.assertEqual(rulebox_apply.call_count, 1)
        self.assertEqual(sorted(rulebox_calls), ["1", "2"])
        self.assertIs(fake_rulebox_many.progress, progress_cb)
        self.assertEqual(write.call_count, 1)
        written_results = write.call_args.args[0]
        self.assertEqual(
            [r.selection.channel_id for r in written_results], ["1", "2"]
        )
        self.assertEqual(write.call_args.args[1], opts.report_dir)
        self.assertEqual(
            write.call_args.kwargs["group_by_site"], opts.group_by_site
        )
        self.assertEqual(paths, paths_out)

    def test_parse_failure_keeps_other_channels_and_skips_rulebox(self) -> None:
        selections = [make_selection("1"), make_selection("2")]
        opts = PipelineOptions(
            out_dir=self.tmp,
            twig_enabled=False,
            rulebox_stages=("export",),
        )

        def fake_fetch(sels, options, **kwargs):
            return {
                sel.channel_id: write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt", "html"
                )
                for sel in sels
            }

        def fake_parse(path: Path):
            if "slimedit_2" in str(path):
                raise parser.ParseError("bad page")
            return parser.ParsedPage(
                [["Imp", "Rule", "Inter", "Main Source"]], False
            )

        seen: list[ChannelResult] = []
        with mock.patch.object(fetcher, "fetch_many", side_effect=fake_fetch):
            with mock.patch.object(parser, "parse_page", side_effect=fake_parse):
                with mock.patch.object(
                    pipeline.rulebox, "apply_many"
                ) as rulebox_apply:
                    with mock.patch.object(
                        reporter, "write_reports", return_value=[]
                    ):
                        results, _ = pipeline.run(
                            selections, opts, on_result=seen.append
                        )

        self.assertEqual(len(seen), 2)
        self.assertTrue(results[0].succeeded)
        self.assertFalse(results[1].succeeded)
        self.assertIn("parse failed: bad page", results[1].error)
        self.assertEqual(rulebox_apply.call_count, 1)
        self.assertEqual(
            [
                r.selection.channel_id
                for r in rulebox_apply.call_args.args[0]
            ],
            ["1"],
        )

    def test_twig_refresh_state_is_shared_between_channels(self) -> None:
        selections = [
            make_selection("600", site_id="100"),
            make_selection("601", site_id="100"),
        ]
        opts = PipelineOptions(out_dir=self.tmp, refresh=True)

        def fake_fetch(sels, options, **kwargs):
            return {
                sel.channel_id: write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt", "html"
                )
                for sel in sels
            }

        captured: list[object] = []

        def fake_twig(
            result, options, auth_file, cancel_event=None, refreshed_sites=None
        ):
            captured.append(refreshed_sites)

        with mock.patch.object(fetcher, "fetch_many", side_effect=fake_fetch):
            with mock.patch.object(
                parser,
                "parse_page",
                return_value=parser.ParsedPage(
                    [["Imp", "Rule", "Inter", "Main Source"]], False
                ),
            ):
                with mock.patch.object(
                    pipeline.twig, "apply_one", side_effect=fake_twig
                ):
                    with mock.patch.object(
                        reporter, "write_reports", return_value=[]
                    ):
                        pipeline.run(selections, opts)

        self.assertEqual(len(captured), 2)
        self.assertIsInstance(captured[0], set)
        self.assertIs(captured[0], captured[1])

    def test_fetch_setup_failure_raises_pipeline_error(self) -> None:
        opts = PipelineOptions(out_dir=self.tmp)
        with mock.patch.object(
            fetcher, "fetch_many", side_effect=fetcher.FetchError("missing auth")
        ):
            with self.assertRaises(pipeline.PipelineError) as ctx:
                pipeline.run([make_selection("1")], opts)
        self.assertIn("fetch setup failed", str(ctx.exception))

    def test_report_error_raises_pipeline_error(self) -> None:
        opts = PipelineOptions(out_dir=self.tmp, twig_enabled=False)
        selections = [make_selection("1")]

        def fake_fetch(sels, options, **kwargs):
            return {
                sel.channel_id: write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt", "html"
                )
                for sel in sels
            }

        with mock.patch.object(fetcher, "fetch_many", side_effect=fake_fetch):
            with mock.patch.object(
                parser,
                "parse_page",
                return_value=parser.ParsedPage(
                    [["Imp", "Rule", "Inter", "Main Source"]], False
                ),
            ):
                with mock.patch.object(
                    reporter,
                    "write_reports",
                    side_effect=reporter.ReportError("disk full"),
                ):
                    with self.assertRaises(pipeline.PipelineError) as ctx:
                        pipeline.run(selections, opts)
        self.assertIn("report write failed", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
