from __future__ import annotations

import contextlib
import io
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
        warning_cb = lambda message: None  # noqa: E731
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
                            on_progress=progress_cb,
                            on_rulebox_progress=progress_cb,
                            on_warning=warning_cb,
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
        self.assertIs(write.call_args.kwargs["on_warning"], warning_cb)
        self.assertIs(write.call_args.kwargs["on_progress"], progress_cb)
        self.assertIsNone(write.call_args.kwargs["cancel_event"])
        self.assertEqual(paths, paths_out)

    def test_cancelled_run_marks_channels_cancelled_not_failed(self) -> None:
        import threading

        selections = [make_selection("1"), make_selection("2")]
        opts = PipelineOptions(out_dir=self.tmp, twig_enabled=False)

        def fake_fetch(sels, options, **kwargs):
            return {
                sel.channel_id: write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt", "html"
                )
                for sel in sels
            }

        cancel_event = threading.Event()
        cancel_event.set()
        seen: list[ChannelResult] = []
        with mock.patch.object(fetcher, "fetch_many", side_effect=fake_fetch):
            with mock.patch.object(
                parser, "parse_page", side_effect=AssertionError("no parse")
            ):
                with mock.patch.object(
                    pipeline.twig, "apply_many", side_effect=AssertionError
                ):
                    with mock.patch.object(
                        reporter, "write_reports", return_value=[]
                    ) as write:
                        results, _ = pipeline.run(
                            selections,
                            opts,
                            on_result=seen.append,
                            cancel_event=cancel_event,
                        )
        self.assertEqual(len(seen), 2)
        for res in results:
            self.assertTrue(res.cancelled)
            self.assertFalse(res.succeeded)
        self.assertIs(write.call_args.kwargs["cancel_event"], cancel_event)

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

    def test_twig_runs_one_batch_and_shares_refresh_state(self) -> None:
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

        captured: list[tuple] = []

        def fake_twig_many(
            results, options, auth_file, cancel_event=None
        ):
            captured.append((list(results), options, auth_file, cancel_event))

        with mock.patch.object(fetcher, "fetch_many", side_effect=fake_fetch):
            with mock.patch.object(
                parser,
                "parse_page",
                return_value=parser.ParsedPage(
                    [["Imp", "Rule", "Inter", "Main Source"]], False
                ),
            ):
                with mock.patch.object(
                    pipeline.twig, "apply_many", side_effect=fake_twig_many
                ) as apply_many:
                    with mock.patch.object(
                        pipeline.twig, "apply_one", side_effect=AssertionError
                    ):
                        with mock.patch.object(
                            reporter, "write_reports", return_value=[]
                        ):
                            pipeline.run(selections, opts)

        self.assertEqual(apply_many.call_count, 1)
        self.assertEqual(len(captured), 1)
        batch, options_arg, auth_file, cancel_event = captured[0]
        self.assertEqual(
            [r.selection.channel_id for r in batch], ["600", "601"]
        )
        self.assertIs(options_arg, opts)
        self.assertEqual(auth_file.name, "pu_auth.json")
        self.assertIsNone(cancel_event)

    def test_parallel_parse_falls_back_to_serial_when_pool_fails(self) -> None:
        selections = [make_selection(str(i)) for i in (1, 2, 3)]
        opts = PipelineOptions(
            out_dir=self.tmp, twig_enabled=False, parse_workers=2
        )

        def fake_fetch(sels, options, **kwargs):
            return {
                sel.channel_id: write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt", "html"
                )
                for sel in sels
            }

        parsed = parser.ParsedPage(
            [["Imp", "Rule", "Inter", "Main Source"]], False
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch.object(
                fetcher, "fetch_many", side_effect=fake_fetch
            ):
                with mock.patch.object(
                    parser, "parse_page", return_value=parsed
                ) as parse:
                    with mock.patch.object(
                        pipeline,
                        "ProcessPoolExecutor",
                        side_effect=RuntimeError("no pool"),
                    ):
                        with mock.patch.object(
                            reporter, "write_reports", return_value=[]
                        ):
                            results, _ = pipeline.run(selections, opts)
        self.assertEqual(parse.call_count, 3)
        self.assertTrue(all(r.succeeded for r in results))
        self.assertIn("falling back to serial", out.getvalue())

    def test_parallel_parse_reports_page_errors_in_order(self) -> None:
        selections = [make_selection(str(i)) for i in (1, 2, 3)]
        opts = PipelineOptions(out_dir=self.tmp, twig_enabled=False)

        def fake_fetch(sels, options, **kwargs):
            return {
                sel.channel_id: write_text(
                    options.html_dir / f"slimedit_{sel.channel_id}.txt",
                    "<html>not a dataflow page</html>",
                )
                for sel in sels
            }

        seen: list[ChannelResult] = []
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch.object(
                fetcher, "fetch_many", side_effect=fake_fetch
            ):
                with mock.patch.object(
                    reporter, "write_reports", return_value=[]
                ):
                    results, _ = pipeline.run(
                        selections, opts, on_result=seen.append
                    )
        self.assertEqual(len(seen), 3)
        self.assertEqual(
            [r.selection.channel_id for r in results], ["1", "2", "3"]
        )
        for res in results:
            self.assertFalse(res.succeeded)
            self.assertIn("parse failed", res.error or "")
        self.assertNotIn("falling back to serial", out.getvalue())

    def test_resolve_parse_workers_bounds(self) -> None:
        self.assertEqual(pipeline._resolve_parse_workers(4, 1), 1)
        self.assertEqual(pipeline._resolve_parse_workers(1, 5), 1)
        self.assertEqual(pipeline._resolve_parse_workers(99, 3), 3)
        self.assertGreaterEqual(pipeline._resolve_parse_workers(0, 4), 1)
        self.assertLessEqual(
            pipeline._resolve_parse_workers(0, 100),
            pipeline.MAX_AUTO_PARSE_WORKERS,
        )

    def test_fetch_setup_failure_raises_pipeline_error(self) -> None:
        opts = PipelineOptions(out_dir=self.tmp)
        with mock.patch.object(
            fetcher, "fetch_many", side_effect=fetcher.FetchError("missing auth")
        ):
            with self.assertRaises(pipeline.PipelineError) as ctx:
                pipeline.run([make_selection("1")], opts)
        self.assertIn("fetch setup failed", str(ctx.exception))

    def test_site_rule_mapping_report_options_are_forwarded(self) -> None:
        opts = PipelineOptions(
            out_dir=self.tmp,
            twig_enabled=False,
            site_rule_mapping_only=True,
            rulebox_attrs=("attr_a", "attr_b"),
            rulebox_attr_match="broad",
        )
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
                    reporter, "write_reports", return_value=[]
                ) as write:
                    pipeline.run(selections, opts)
        kwargs = write.call_args.kwargs
        self.assertTrue(kwargs["site_rule_mapping_only"])
        self.assertEqual(kwargs["rulebox_attrs"], ("attr_a", "attr_b"))
        self.assertEqual(kwargs["rulebox_attr_match"], "broad")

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
