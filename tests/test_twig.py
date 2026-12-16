from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import focus, twig
from core.models import ChannelResult, PipelineOptions
from tests import make_selection


class TwigHelpersTests(unittest.TestCase):
    def test_extract_templates_unescapes_and_reads_attributes_with_gt(self) -> None:
        html = (
            '<textarea name="template"></textarea>'
            '<textarea name="template" placeholder="<look for>:<assign>">'
            "{{ a &lt; b }}"
            "</textarea>"
            '<textarea name="other">ignored</textarea>'
        )
        self.assertEqual(twig.extract_templates(html), ["{{ a < b }}"])

    def test_extract_refs_strips_comments_and_builtin(self) -> None:
        refs = twig.extract_refs(
            ["{{ currentValue }} {# hidden_ref #} {{ product.title }}"]
        )
        self.assertIn("product", refs)
        self.assertIn("title", refs)
        self.assertNotIn("currentValue", refs)
        self.assertNotIn("hidden_ref", refs)

    def test_has_text_template_4_and_6_columns(self) -> None:
        rows4 = [["Imp", "Text Template {{ Imp }}", "Inter", "Main Source"]]
        rows4_export_like = [["Imp", "plain", "Inter", "Main Source"]]
        rows6 = [
            ["Imp", "plain", "Inter", "Text Template {{ Inter }}", "Exp", "Src"]
        ]
        self.assertTrue(twig.has_text_template(rows4))
        self.assertFalse(twig.has_text_template(rows4_export_like))
        self.assertTrue(twig.has_text_template(rows6))
        self.assertFalse(twig.has_text_template([]))
        self.assertFalse(twig.has_text_template(None))

    def test_collect_targets_4_column_only_intermediate(self) -> None:
        rows4 = [["Imp", "Text Template {{ Imp }}", "Inter", "Main Source"]]
        targets = twig.collect_targets(rows4, "")
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].stage, focus.STAGE_INTERMEDIATE)
        self.assertEqual(targets[0].attr, "Inter")
        self.assertEqual(targets[0].url_id, "Inter")
        self.assertEqual(targets[0].key, ("intermediate", "Inter"))

    def test_collect_targets_export_needs_field_id(self) -> None:
        html = (
            '<a href="/index/slimedit/site/100/channel/600/ef/c%3A77/focus/export"'
            ' title="Exp &amp; Attr">x</a>'
        )
        rows6 = [
            ["Imp", "R", "Inter", "Text Template {{ Inter }}", "Exp & Attr", "Src"]
        ]
        targets = twig.collect_targets(rows6, html)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].stage, focus.STAGE_EXPORT)
        self.assertEqual(targets[0].attr, "Exp & Attr")
        self.assertEqual(targets[0].url_id, "c%3A77")

        with contextlib.redirect_stdout(io.StringIO()) as out:
            skipped = twig.collect_targets(rows6, "")
        self.assertEqual(skipped, [])
        self.assertIn("no export field id", out.getvalue())

    def test_collect_targets_intermediate_before_export(self) -> None:
        html = (
            '<a href="/index/slimedit/site/100/channel/600/ef/c%3A1/focus/export"'
            ' title="Exp">x</a>'
        )
        rows = [
            [
                "Imp",
                "Text Template {{ Imp }}",
                "Inter",
                "Text Template {{ Inter }}",
                "Exp",
                "Src",
            ]
        ]
        targets = twig.collect_targets(rows, html)
        self.assertEqual(
            [t.key for t in targets],
            [("intermediate", "Inter"), ("export", "Exp")],
        )


class AugmentRowsTests(unittest.TestCase):
    def test_4_column_augment_keeps_row_width_and_order(self) -> None:
        rows = [
            ["Imp1", "Rule1", "Inter1", "Main Source"],
            ["Foo", "Text Template {{ Imp1 }}", "Inter2", "Additional - src"],
        ]
        result = twig.augment_rows(
            rows, {("intermediate", "Inter2"): ["{{ Imp1 }}"]}
        )
        self.assertEqual(result.added, 1)
        self.assertEqual(result.twig_indexes, {2})
        new_row = result.rows[2]
        self.assertEqual(len(new_row), 4)
        self.assertEqual(
            new_row,
            ["Imp1", "Text Template {{ Imp1 }}", "Inter2", "Main Source"],
        )
        self.assertTrue(all(len(r) == 4 for r in result.rows))

    def test_4_column_missing_source_marker(self) -> None:
        rows = [
            ["Imp1", "Rule1", "Inter1", " "],
            ["Foo", "Text Template {{ Imp1 }}", "Inter2", " "],
        ]
        result = twig.augment_rows(
            rows, {("intermediate", "Inter2"): ["{{ Imp1 }}"]}
        )
        self.assertEqual(result.added, 1)
        self.assertEqual(result.rows[2][3], twig.MISSING_SOURCE)

    def test_intermediate_ignores_non_import_refs_and_existing_pairs(self) -> None:
        rows = [
            ["Imp1", "Rule1", "Inter1", "Src"],
            ["Imp2", "Text Template {{ Imp1 }}", "Inter2", "Src"],
        ]
        self.assertEqual(
            twig.augment_rows(
                rows, {("intermediate", "Inter2"): ["{{ Unknown }}"]}
            ).added,
            0,
        )
        self.assertEqual(
            twig.augment_rows(
                rows, {("intermediate", "Inter1"): ["{{ Imp1 }}"]}
            ).added,
            0,
        )

    def test_6_column_intermediate_generates_six_columns(self) -> None:
        rows = [
            ["Imp1", "Rule1", "Inter1", "ExpRule1", "Exp1", "Main Source"],
            ["Foo", "Text Template {{ Imp1 }}", "Inter2", "ExpRule2", "Exp2", "Other"],
        ]
        result = twig.augment_rows(
            rows, {("intermediate", "Inter2"): ["{{ Imp1 }}"]}
        )
        self.assertEqual(result.added, 1)
        self.assertEqual(result.twig_indexes, {2})
        self.assertEqual(
            result.rows[2],
            [
                "Imp1",
                "Text Template {{ Imp1 }}",
                "Inter2",
                "ExpRule2",
                "Exp2",
                "Main Source",
            ],
        )
        self.assertTrue(all(len(r) == 6 for r in result.rows))

    def test_export_template_generates_import_dependencies(self) -> None:
        rows = [
            ["Imp1", "R1", "Inter1", "OldRule", "Exp1", "Src1"],
            ["Imp2", "R2", "Inter1", "OldRule", "Exp1", "Src2"],
            ["Imp3", "R3", "Inter2", "Text Template {{ Inter1 }}", "Exp2", "Src3"],
        ]
        result = twig.augment_rows(
            rows, {("export", "Exp2"): ["Text Template {{ Inter1 }}"]}
        )
        self.assertEqual(result.added, 2)
        self.assertEqual(result.twig_indexes, {3, 4})
        self.assertEqual(
            result.rows[3],
            [
                "Imp1",
                "R1",
                "Inter1",
                "Text Template {{ Inter1 }}",
                "Exp2",
                "Src1",
            ],
        )
        self.assertEqual(result.rows[4][0], "Imp2")
        self.assertTrue(all(len(r) == 6 for r in result.rows))

    def test_export_template_ignores_non_intermediate_refs(self) -> None:
        rows = [
            ["Imp1", "R1", "Inter1", "Rule", "Exp1", "Src1"],
            ["Imp2", "R2", "Inter2", "Text Template {{ Imp1 }}", "Exp2", "Src2"],
        ]
        result = twig.augment_rows(
            rows, {("export", "Exp2"): ["Text Template {{ Imp1 }}"]}
        )
        self.assertEqual(result.added, 0)
        self.assertEqual(result.rows, rows)

    def test_empty_templates_returns_copy(self) -> None:
        rows = [["Imp1", "Rule", "Inter1", "Src"]]
        result = twig.augment_rows(rows, {})
        self.assertEqual(result.added, 0)
        self.assertEqual(result.rows, rows)
        self.assertIsNot(result.rows, rows)


class TwigCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_twig_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_cache_roundtrip_and_corrupt_file(self) -> None:
        path = twig.cache_path(self.tmp, "600")
        data = {
            ("intermediate", "Inter"): ["Text Template {{ Imp }}"],
            ("export", "Exp"): ["{{ Inter }}"],
        }
        twig.save_cache(path, data)
        self.assertEqual(twig.load_cache(path), data)

        path.write_text("not json", encoding="utf-8")
        self.assertEqual(twig.load_cache(path), {})
        self.assertEqual(twig.load_cache(self.tmp / "missing.json"), {})


class TwigApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_twig_apply_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.sel = make_selection("600")
        self.auth = self.tmp / "auth.json"

    def _opts(self, **kwargs) -> PipelineOptions:
        return PipelineOptions(out_dir=self.tmp, **kwargs)

    def _result(self, rows) -> ChannelResult:
        return ChannelResult(selection=self.sel, rows=[list(r) for r in rows])

    def _page_html(self) -> str:
        return (
            '<html><body><textarea name="template">{{ Imp }}</textarea>'
            "</body></html>"
        )

    def test_apply_one_fetches_and_appends_rows(self) -> None:
        rows = [
            ["Imp", "Rule", "Inter1", "Main Source"],
            ["Foo", "Text Template {{ Imp }}", "Inter2", "Other Source"],
        ]
        result = self._result(rows)
        seen = []

        def fake_pages(targets, site_id, channel_id, auth_file, cancel_event=None):
            seen.append((list(targets), site_id, channel_id, auth_file))
            return [focus.FocusPage(t, html=self._page_html()) for t in targets]

        with mock.patch.object(twig.focus, "fetch_pages", side_effect=fake_pages):
            twig.apply_one(result, self._opts(), self.auth)

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1:], ("100", "600", self.auth))
        self.assertEqual(len(result.rows), 3)
        self.assertEqual(
            result.rows[2],
            ["Imp", "Text Template {{ Imp }}", "Inter2", "Main Source"],
        )
        self.assertEqual(result.twig_rows, {2})
        cache = twig.cache_path(self._opts().twig_cache_dir, "600")
        self.assertTrue(cache.exists())

    def test_apply_one_uses_cache_unless_refresh(self) -> None:
        rows = [
            ["Imp", "Rule", "Inter1", "Main Source"],
            ["Foo", "Text Template {{ Imp }}", "Inter2", "Other Source"],
        ]

        with mock.patch.object(
            twig.focus,
            "fetch_pages",
            side_effect=lambda targets, *a, **k: [
                focus.FocusPage(t, html=self._page_html()) for t in targets
            ],
        ):
            first = self._result(rows)
            twig.apply_one(first, self._opts(), self.auth)

        second = self._result(rows)
        with mock.patch.object(
            twig.focus, "fetch_pages", side_effect=AssertionError("should not fetch")
        ):
            twig.apply_one(second, self._opts(), self.auth)
        self.assertEqual(second.twig_rows, {2})

        refreshed = self._result(rows)
        with mock.patch.object(
            twig.focus,
            "fetch_pages",
            side_effect=lambda targets, *a, **k: [
                focus.FocusPage(t, html=self._page_html()) for t in targets
            ],
        ) as fetch:
            twig.apply_one(refreshed, self._opts(refresh=True), self.auth)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(refreshed.twig_rows, {2})

    def test_apply_one_page_error_leaves_rows_and_does_not_cache(self) -> None:
        rows = [["Imp", "Text Template {{ Imp }}", "Inter", "Main Source"]]
        result = self._result(rows)

        def failing_pages(targets, *a, **k):
            return [focus.FocusPage(t, error="HTTP 500") for t in targets]

        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(twig.focus, "fetch_pages", side_effect=failing_pages):
                twig.apply_one(result, self._opts(), self.auth)

        self.assertEqual(result.rows, rows)
        self.assertEqual(result.twig_rows, set())
        cache = twig.cache_path(self._opts().twig_cache_dir, "600")
        self.assertFalse(cache.exists())

    def test_apply_one_never_raises(self) -> None:
        rows = [["Imp", "Text Template {{ Imp }}", "Inter", "Main Source"]]
        result = self._result(rows)
        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(
                twig.focus, "fetch_pages", side_effect=RuntimeError("boom")
            ):
                twig.apply_one(result, self._opts(), self.auth)
        self.assertEqual(result.rows, rows)
        self.assertEqual(result.twig_rows, set())

    def test_apply_one_no_targets_does_nothing(self) -> None:
        rows = [["Imp", "Plain rule", "Inter", "Main Source"]]
        result = self._result(rows)
        with mock.patch.object(
            twig.focus, "fetch_pages", side_effect=AssertionError("should not fetch")
        ):
            twig.apply_one(result, self._opts(), self.auth)
        self.assertEqual(result.rows, rows)
        self.assertEqual(result.twig_rows, set())


if __name__ == "__main__":
    unittest.main()
