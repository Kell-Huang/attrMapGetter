from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

from core import reporter, rulebox
from core.connections import ConnectionMap
from core.models import ChannelResult
from tests import make_selection


def _make_box(
    *,
    attribute: str = "ExpAttr",
    stage: str = "export",
    order: int = 1,
    display_title: str = "Append Column",
    title: str = "append_col",
    description: str = "Append value",
    params: tuple = (),
    segments: tuple = ("segment A",),
    schedule: str = "Always execute",
    tags: tuple = ("t1", "t2"),
    groups: tuple = ("g1",),
    box_id: str = "501",
    pid: str = "p1",
    paused: bool = False,
) -> rulebox.RuleBox:
    return rulebox.RuleBox(
        stage=stage,
        attribute=attribute,
        order=order,
        box_id=box_id,
        pid=pid,
        title=title,
        paused=paused,
        segments=segments,
        schedule=schedule,
        tags=tags,
        groups=groups,
        params=params,
        display_title=display_title,
        description=description,
    )


class FormattingHelperTests(unittest.TestCase):
    def test_title_case(self) -> None:
        self.assertEqual(reporter._title_case("append/prepend column"), "Append/Prepend Column")
        self.assertEqual(reporter._title_case("load if empty"), "Load if Empty")
        self.assertEqual(reporter._title_case(""), "")
        self.assertEqual(reporter._title_case("hello world"), "Hello World")

    def test_rulebox_title_prefers_display_title(self) -> None:
        box = _make_box(display_title="Append Column", title="append_col")
        self.assertEqual(reporter._rulebox_title(box), "Append Column")
        box = _make_box(display_title="", title="append column")
        self.assertEqual(reporter._rulebox_title(box), "Append Column")

    def test_format_rulebox_params(self) -> None:
        params = (
            rulebox.RuleBoxParam("Mode", "mode", "select", "Text After", ("First", "Text After")),
            rulebox.RuleBoxParam("Template", "template", "textarea", "Line1\r\nLine2"),
            rulebox.RuleBoxParam("Empty", "empty", "text", "   "),
            rulebox.RuleBoxParam("", "flag", "checkbox", "true"),
        )
        box = _make_box(params=params)
        self.assertEqual(
            reporter._format_rulebox_params(box),
            "Mode: Text After\nTemplate:\nLine1\nLine2\nEmpty: (empty)\nflag: true",
        )
        self.assertEqual(reporter._format_rulebox_params(_make_box(params=())), "")

    def test_rulebox_display_combines_title_and_parameters(self) -> None:
        params = (
            rulebox.RuleBoxParam("Mode", "mode", "select", "Text After", ("First", "Text After")),
            rulebox.RuleBoxParam("Value", "value", "text", "<p>"),
        )
        box = _make_box(display_title="Append Column", params=params)
        title, description, detailed = reporter._rulebox_display(box)
        self.assertEqual(title, "Append Column")
        self.assertEqual(description, "Append value")
        self.assertEqual(
            detailed,
            "Append Column\nMode: Text After\nValue: <p>",
        )
        # No parameters: detailed cell is just the title (no trailing newline).
        no_params_box = _make_box(display_title="Trim")
        title, _description, detailed = reporter._rulebox_display(no_params_box)
        self.assertEqual(title, "Trim")
        self.assertEqual(detailed, "Trim")

        # Missing title with parameters: no leading newline.
        untitled = _make_box(
            display_title="",
            title="",
            params=(rulebox.RuleBoxParam("Mode", "mode", "text", "append"),),
        )
        _title, _description, detailed = reporter._rulebox_display(untitled)
        self.assertEqual(detailed, "Mode: append")

    def test_excel_safe(self) -> None:
        self.assertIsNone(reporter._excel_safe(None))
        self.assertEqual(reporter._excel_safe(5), 5)
        self.assertEqual(reporter._excel_safe("a\x00b\x0b"), "ab")
        long_text = "x" * 33000
        clipped = reporter._excel_safe(long_text)
        self.assertIsInstance(clipped, str)
        self.assertLessEqual(len(clipped), reporter._EXCEL_CELL_MAX)
        self.assertIn("truncated", clipped)

    def test_sanitize_filename_and_unique_filename(self) -> None:
        self.assertEqual(reporter._sanitize_filename("a:b/c", "1"), "a_b_c")
        self.assertEqual(reporter._sanitize_filename("   ", "7"), "7")
        self.assertEqual(reporter._sanitize_filename(". .", "fallback"), "fallback")
        used: set[str] = set()
        self.assertEqual(reporter._unique_filename("Name", "7", used), "Name")
        self.assertEqual(reporter._unique_filename("Name", "7", used), "Name__7")
        self.assertEqual(reporter._unique_filename("Name", "7", used), "Name__7_2")


class ChannelBlockTests(unittest.TestCase):
    def test_4_column_block(self) -> None:
        wb = Workbook()
        ws = wb.active
        result = ChannelResult(
            selection=make_selection("500", channel_name="Channel"),
            rows=[
                ["Imp", "Rule", "Inter", "Main Source"],
                [" ", "Rule2", "Inter2", "Missing Source"],
            ],
            twig_rows={1},
            has_export=False,
        )
        next_row = reporter._write_channel_block(ws, 1, result)
        self.assertEqual(next_row, 5)
        self.assertEqual(
            [ws.cell(2, c).value for c in range(1, 6)], reporter.HEADER_4
        )
        self.assertIsNone(ws.cell(2, 6).value)
        self.assertIn("500", ws.cell(1, 1).value)
        self.assertIn("A1:E1", [str(r) for r in ws.merged_cells.ranges])
        self.assertEqual(ws.cell(3, 1).value, "Imp")
        self.assertEqual(ws.cell(3, 2).value, "—")  # no link info -> dash
        self.assertEqual(ws.cell(3, 4).value, "Inter")
        self.assertIsNone(ws.cell(4, 1).value)  # blank values become empty cells
        self.assertEqual(ws.cell(4, 2).value, "—")
        # Twig row is highlighted.
        self.assertEqual(ws.cell(4, 1).fill.fill_type, "solid")
        # Orphan intermediate cell is highlighted (import missing).
        self.assertEqual(ws.cell(4, 4).fill.fill_type, "solid")

    def test_6_column_block(self) -> None:
        wb = Workbook()
        ws = wb.active
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp", "R", "Inter", "ExpRule", "Exp", "Src"]],
            has_export=True,
        )
        next_row = reporter._write_channel_block(ws, 1, result)
        self.assertEqual(next_row, 4)
        self.assertEqual(
            [ws.cell(2, c).value for c in range(1, 9)], reporter.HEADER_6
        )
        self.assertIn("A1:H1", [str(r) for r in ws.merged_cells.ranges])
        self.assertEqual(
            [ws.cell(3, c).value for c in range(1, 9)],
            ["Imp", "—", "R", "Inter", "—", "ExpRule", "Exp", "Src"],
        )


class ConnectionColumnTests(unittest.TestCase):
    def _write(self, result):
        wb = Workbook()
        ws = wb.active
        reporter._write_channel_block(ws, 1, result)
        return ws

    def test_main_sub_warning_and_error_labels_and_fills(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[
                ["ImpMain", "IR", "Inter", "ER", "ExpMain", "Src"],
                ["ImpSub", "IR", "Inter", "ER", "ExpSub", "Src"],
                ["[Column not defined]", "IR", "Inter", "ER", "ExpMain", "Src"],
                ["ImpMain", "IR", "Broken", "ER", "ExpBroken", "Src"],
                [" ", "IR", "Inter", "ER", "ExpMain", "Src"],
                ["ImpMain", "IR", "Inter", "ER", " ", "Src"],
            ],
            has_export=True,
            connections=ConnectionMap(
                import_links={
                    ("ImpMain", "Inter"): "Main",
                    ("ImpSub", "Inter"): "Sub",
                    ("[Column not defined]", "Inter"): "Warning Connection",
                    ("ImpMain", "Broken"): "Main",
                },
                export_links={
                    ("Inter", "ExpMain"): "Main",
                    ("Inter", "ExpSub"): "Sub",
                    ("Broken", "ExpBroken"): "Main",
                },
            ),
            empty_ruleboxes={
                ("intermediate", "broken"),
                ("export", "expbroken"),
            },
        )
        ws = self._write(result)
        self.assertEqual(
            [ws.cell(2, c).value for c in range(1, 9)], reporter.HEADER_6
        )
        expected = [
            ("Main", "Main"),
            ("Sub", "Sub"),
            ("Warning Connection", "Main"),
            ("Error Connection", "Error Connection"),
            ("—", "Main"),
            ("Main", "—"),
        ]
        for offset, (imp_label, exp_label) in enumerate(expected):
            row = 3 + offset
            self.assertEqual(ws.cell(row, 2).value, imp_label)
            self.assertEqual(ws.cell(row, 5).value, exp_label)

        def color(cell) -> str:
            return str(cell.fill.start_color.rgb)

        self.assertNotEqual(ws.cell(3, 2).fill.fill_type, "solid")
        self.assertTrue(color(ws.cell(4, 2)).endswith("E3F2FD"))
        self.assertTrue(color(ws.cell(4, 5)).endswith("E3F2FD"))
        self.assertTrue(color(ws.cell(5, 2)).endswith("FFF2CC"))
        self.assertTrue(color(ws.cell(6, 2)).endswith("FDE7E9"))
        self.assertTrue(color(ws.cell(6, 5)).endswith("FDE7E9"))

    def test_error_requires_confirmed_empty_rulebox_target(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["ImpMain", "IR", "Broken", "ER", "ExpBroken", "Src"]],
            has_export=True,
            connections=ConnectionMap(
                import_links={("ImpMain", "Broken"): "Main"},
                export_links={("Broken", "ExpBroken"): "Main"},
            ),
        )
        ws = self._write(result)
        self.assertEqual(ws.cell(3, 2).value, "Main")
        self.assertEqual(ws.cell(3, 5).value, "Main")

    def test_twig_rows_label_only_the_synthetic_edge(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[
                ["Imp", "R", "Inter", "ER", "Exp", "Src"],
                ["ImpTwigRef", "R", "Inter", "ER", "Exp", "Src"],
                ["Imp", "R", "Inter", "ER", "ExpTwig", "Src"],
            ],
            twig_rows={1, 2},
            has_export=True,
            connections=ConnectionMap(
                import_links={("Imp", "Inter"): "Main"},
                # The synthetic pairs (ImpTwigRef -> Inter, Inter -> ExpTwig)
                # are deliberately absent from the parsed graph.
                export_links={("Inter", "Exp"): "Main"},
            ),
        )
        ws = self._write(result)
        # Normal row.
        self.assertEqual(ws.cell(3, 2).value, "Main")
        self.assertEqual(ws.cell(3, 5).value, "Main")
        # Intermediate-template twig row: synthetic import edge, real export.
        self.assertEqual(ws.cell(4, 2).value, "Twig Reference")
        self.assertEqual(ws.cell(4, 5).value, "Main")
        # Export-template twig row: real import edge, synthetic export edge.
        self.assertEqual(ws.cell(5, 2).value, "Main")
        self.assertEqual(ws.cell(5, 5).value, "Twig Reference")
        self.assertEqual(ws.cell(4, 2).fill.fill_type, "solid")
        self.assertEqual(ws.cell(5, 5).fill.fill_type, "solid")


class RuleboxesSheetTests(unittest.TestCase):
    def test_ruleboxes_sheet_rows_and_layout(self) -> None:
        wb = Workbook()
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]],
            has_export=True,
        )
        box = _make_box(
            params=(
                rulebox.RuleBoxParam(
                    label="Mode",
                    name="mode",
                    kind="select",
                    value="Text After",
                    options=("First", "Text After"),
                ),
            ),
            paused=True,
        )
        unmatched = _make_box(attribute="NotInRows", display_title="Other")
        reporter._write_ruleboxes_sheet(wb, result, [box, unmatched])
        ws = wb["Ruleboxes"]
        headers = [ws.cell(1, c).value for c in range(1, 15)]
        self.assertEqual(headers, reporter.RULEBOX_HEADERS)
        self.assertEqual(
            headers,
            [
                "Row",
                "Stage",
                "Attribute",
                "Order",
                "Rulebox Title",
                "Description",
                "Detailed Rulebox",
                "Status",
                "Segments",
                "Schedule",
                "Tags",
                "Groups",
                "Box ID",
                "PID",
            ],
        )
        self.assertNotIn("Parameters", headers)
        self.assertNotIn("Rulebox", headers)
        row = [ws.cell(2, c).value for c in range(1, 15)]
        self.assertEqual(
            row,
            [
                3,
                "Export",
                "ExpAttr",
                1,
                "Append Column",
                "Append value",
                "Append Column\nMode: Text After",
                "Paused",
                "segment A",
                "Always execute",
                "t1, t2",
                "g1",
                "501",
                "p1",
            ],
        )
        unmatched_row = [ws.cell(3, c).value for c in range(1, 5)]
        self.assertIn(unmatched_row[0], (None, ""))
        self.assertEqual(unmatched_row[1], "Export")
        self.assertEqual(unmatched_row[2], "NotInRows")
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws.auto_filter.ref, "A1:N3")
        for col in reporter._RULEBOX_WRAP_COLS:
            self.assertTrue(ws.cell(2, col).alignment.wrap_text)
        self.assertFalse(ws.cell(2, 3).alignment.wrap_text)

    def test_formula_like_title_is_written_as_text(self) -> None:
        wb = Workbook()
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]],
            has_export=True,
        )
        box = _make_box(display_title="", title="=SUM(1)")
        reporter._write_ruleboxes_sheet(wb, result, [box])
        tmp = Path(tempfile.mkdtemp(prefix="amg_reporter_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        path = tmp / "out.xlsx"
        wb.save(path)
        reloaded = load_workbook(path, data_only=False)
        for col in (5, 7):  # Rulebox Title and Detailed Rulebox
            cell = reloaded["Ruleboxes"].cell(2, col)
            self.assertEqual(cell.value, "=SUM(1)")
            self.assertEqual(cell.data_type, "s")


class FirstSheetDetailedRuleboxTests(unittest.TestCase):
    def _write(self, result):
        wb = Workbook()
        ws = wb.active
        reporter._write_channel_block(ws, 1, result)
        return wb, ws

    def test_replaces_rule_and_export_rule_with_detailed_text(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[
                ["Imp1", "IntTitle", "InterA", "ExpTitle", "ExpAttr", "Src1"],
                ["Imp2", "IntTitle2", "InterB", "ExpTitle", "ExpAttr", "Src2"],
            ],
            has_export=True,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    display_title="Int Box",
                    order=1,
                    params=(
                        rulebox.RuleBoxParam(
                            "Mode", "mode", "text", "keep"
                        ),
                    ),
                ),
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    display_title="Exp One",
                    order=1,
                    params=(
                        rulebox.RuleBoxParam(
                            "Value", "value", "text", "1"
                        ),
                    ),
                ),
                _make_box(
                    stage="export",
                    attribute="expattr",
                    display_title="Exp Two",
                    order=2,
                ),
            ],
        )
        _wb, ws = self._write(result)
        detail_export = "1.Exp One\nValue: 1\n\n2.Exp Two"
        self.assertEqual(ws.cell(3, 1).value, "Imp1")
        self.assertEqual(ws.cell(3, 3).value, "Int Box\nMode: keep")
        self.assertEqual(ws.cell(3, 4).value, "InterA")
        self.assertEqual(ws.cell(3, 6).value, detail_export)
        self.assertEqual(ws.cell(3, 7).value, "ExpAttr")
        self.assertEqual(ws.cell(3, 8).value, "Src1")
        # Rows sharing the same Export attribute also get the detail.
        self.assertEqual(ws.cell(4, 3).value, "IntTitle2")
        self.assertEqual(ws.cell(4, 6).value, detail_export)
        for col in (3, 6):
            self.assertTrue(ws.cell(3, col).alignment.wrap_text)
        self.assertGreater(
            ws.row_dimensions[3].height, reporter.ROW_HEIGHT_DATA
        )
        self.assertEqual(
            [ws.cell(2, c).value for c in range(1, 9)],
            reporter.HEADER_6,
        )

    def test_4_column_sheet_replaces_only_rule_column(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp1", "IntTitle", "InterA", "Src1"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    display_title="Int Box",
                    params=(
                        rulebox.RuleBoxParam(
                            "Mode", "mode", "text", "keep"
                        ),
                    ),
                ),
            ],
        )
        _wb, ws = self._write(result)
        self.assertEqual(ws.cell(3, 3).value, "Int Box\nMode: keep")
        self.assertEqual(ws.cell(3, 5).value, "Src1")

    def test_detailed_boxes_keep_order_and_paused_state(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[
                ["Imp1", "IntTitle", "InterA", "ExpTitle", "ExpAttr", "Src1"],
            ],
            has_export=True,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    display_title="Int Box",
                    paused=True,
                ),
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    display_title="Exp One",
                    order=1,
                    paused=True,
                ),
                _make_box(
                    stage="export",
                    attribute="expattr",
                    display_title="Exp Two",
                    order=2,
                    params=(
                        rulebox.RuleBoxParam("Value", "value", "text", "2"),
                    ),
                ),
            ],
        )
        _wb, ws = self._write(result)
        # Single box: no number (same as the overview rule text).
        self.assertEqual(
            ws.cell(3, 3).value, "Int Box(🚫Paused)"
        )
        # Several boxes: numbered in rule order, paused marker on the title.
        self.assertEqual(
            ws.cell(3, 6).value,
            "1.Exp One(🚫Paused)\n\n2.Exp Two\nValue: 2",
        )

    def test_original_rule_text_kept_without_matching_box(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp1", "IntTitle", "InterA", "ExpTitle", "ExpAttr", "Src1"]],
            has_export=True,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="OtherAttr",
                    display_title="Other Box",
                )
            ],
        )
        _wb, ws = self._write(result)
        self.assertEqual(ws.cell(3, 3).value, "IntTitle")
        self.assertEqual(ws.cell(3, 6).value, "ExpTitle")

    def test_detailed_rulebox_formula_like_text_stays_text(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp1", "IntTitle", "InterA", "ExpTitle", "ExpAttr", "Src1"]],
            has_export=True,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    display_title="=SUM(1)",
                )
            ],
        )
        tmp = Path(tempfile.mkdtemp(prefix="amg_first_sheet_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(tmp, ignore_errors=True)
        )
        path = tmp / "out.xlsx"
        wb, ws = self._write(result)
        wb.save(path)
        reloaded = load_workbook(path, data_only=False)
        cell = reloaded.active.cell(3, 6)
        self.assertEqual(cell.value, "=SUM(1)")
        self.assertEqual(cell.data_type, "s")


class WriteReportsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_write_reports_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.ok_result = ChannelResult(
            selection=make_selection(
                "500", project_name="My Project", channel_name="Channel"
            ),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
        )

    def test_writes_success_report_and_errors_workbook(self) -> None:
        failed = ChannelResult(
            selection=make_selection("501", project_name="My Project"),
            error="ERROR: boom",
        )
        paths = reporter.write_reports([self.ok_result, failed], self.tmp)
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0].parent, self.tmp / "My Project" / "Site")
        self.assertEqual(paths[0].name.split("__")[0], "Channel")
        self.assertTrue(paths[0].exists())
        errors_path = self.tmp / reporter.ERRORS_FILENAME
        self.assertTrue(errors_path.exists())
        wb = load_workbook(paths[0])
        ws = wb[wb.sheetnames[0]]
        self.assertEqual(ws.cell(2, 1).value, "Import")

        err_wb = load_workbook(errors_path)
        err_ws = err_wb["Errors"]
        self.assertEqual(err_ws.cell(2, 4).value, "501")
        self.assertEqual(err_ws.cell(2, 6).value, "ERROR: boom")

    def test_reports_grouped_by_project_and_site(self) -> None:
        results = [
            ChannelResult(
                selection=make_selection(
                    "500", project_name="Proj", site_id="100",
                    site_name="Shop A", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
            ChannelResult(
                selection=make_selection(
                    "501", project_name="Proj", site_id="200",
                    site_name="Shop B", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
            ChannelResult(
                selection=make_selection(
                    "502", project_name="Proj", site_id="100",
                    site_name="Shop A", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
        ]
        paths = reporter.write_reports(results, self.tmp)
        self.assertEqual(
            [p.parent for p in paths],
            [
                self.tmp / "Proj" / "Shop A",
                self.tmp / "Proj" / "Shop B",
                self.tmp / "Proj" / "Shop A",
            ],
        )
        # Duplicate channel names are only disambiguated inside one site.
        self.assertEqual(paths[0].name.split("__")[0], "Feed")
        self.assertEqual(paths[1].name.split("__")[0], "Feed")
        self.assertTrue(paths[2].name.startswith("Feed__502__"))
        for path in paths:
            self.assertTrue(path.exists())

    def test_duplicate_site_names_get_site_id_suffix(self) -> None:
        results = [
            ChannelResult(
                selection=make_selection(
                    "500", project_name="Proj", site_id="100",
                    site_name="Shop", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
            ChannelResult(
                selection=make_selection(
                    "501", project_name="Proj", site_id="200",
                    site_name="Shop", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
        ]
        paths = reporter.write_reports(results, self.tmp)
        self.assertEqual(
            [p.parent.name for p in paths], ["Shop", "Shop__200"]
        )
        self.assertEqual(paths[0].parent.parent, self.tmp / "Proj")
        self.assertEqual(paths[1].parent.parent, self.tmp / "Proj")

    def test_group_by_site_false_writes_under_project_only(self) -> None:
        results = [
            ChannelResult(
                selection=make_selection(
                    "500", project_name="Proj", site_id="100",
                    site_name="Shop A", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
            ChannelResult(
                selection=make_selection(
                    "501", project_name="Proj", site_id="200",
                    site_name="Shop B", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
        ]
        paths = reporter.write_reports(results, self.tmp, group_by_site=False)
        self.assertEqual(
            [p.parent for p in paths], [self.tmp / "Proj", self.tmp / "Proj"]
        )
        self.assertEqual(paths[0].name.split("__")[0], "Feed")
        self.assertTrue(paths[1].name.startswith("Feed__501__"))
        for path in paths:
            self.assertTrue(path.exists())

    def test_group_by_site_default_reads_settings(self) -> None:
        flat = dict(reporter._report)
        flat["group_by_site"] = False
        with mock.patch.object(reporter, "_report", flat):
            paths = reporter.write_reports([self.ok_result], self.tmp)
        self.assertEqual(paths[0].parent, self.tmp / "My Project")

    def test_case_only_site_and_channel_names_do_not_collide(self) -> None:
        results = [
            ChannelResult(
                selection=make_selection(
                    "500", project_name="Proj", site_id="100",
                    site_name="Shop", channel_name="Feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
            ChannelResult(
                selection=make_selection(
                    "501", project_name="Proj", site_id="200",
                    site_name="shop", channel_name="feed",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
            ),
        ]
        paths = reporter.write_reports(results, self.tmp)
        self.assertEqual(paths[0].parent.name.casefold(), "shop")
        self.assertEqual(paths[1].parent.name.casefold(), "shop__200")

        flat_dir = self.tmp / "flat"
        flat = reporter.write_reports(results, flat_dir, group_by_site=False)
        self.assertEqual(
            flat[0].name.split("__")[0].casefold(), "feed"
        )
        self.assertTrue(flat[1].name.startswith("feed__501__"))

    def test_stale_errors_file_removed_when_no_failures(self) -> None:
        stale = self.tmp / reporter.ERRORS_FILENAME
        stale.write_text("old", encoding="utf-8")
        paths = reporter.write_reports([self.ok_result], self.tmp)
        self.assertEqual(len(paths), 1)
        self.assertFalse(stale.exists())

    def test_success_with_ruleboxes_adds_sheet(self) -> None:
        result = ChannelResult(
            selection=make_selection("500", channel_name="Channel"),
            rows=[["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]],
            has_export=False,
            ruleboxes=[_make_box(attribute="ExpAttr")],
        )
        paths = reporter.write_reports([result], self.tmp)
        self.assertEqual(len(paths), 2)
        wb = load_workbook(paths[0])
        self.assertIn("Ruleboxes", wb.sheetnames)
        self.assertEqual(paths[1].parent, self.tmp)
        self.assertRegex(
            paths[1].name,
            rf"^{reporter.RULEBOX_SUMMARY_PREFIX}__\d{{8}}_\d{{6}}\.xlsx$",
        )


class RuleboxSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_summary_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_summary_single_sheet_ordering_and_identifiers(self) -> None:
        r1 = ChannelResult(
            selection=make_selection(
                "500",
                project_id="p1",
                project_name="Proj A",
                site_id="100",
                site_name="Site A",
                channel_name="Feed A",
            ),
            rows=[
                ["Imp1", "Rule1", "Inter1", "ExpRule1", "ExpAttr1", "Src1"],
                ["Imp2", "Rule2", "Inter2", "ExpRule2", "ExpAttr2", "Src2"],
            ],
            has_export=True,
            ruleboxes=[
                _make_box(
                    attribute="ExpAttr1",
                    stage="export",
                    order=2,
                    display_title="Box E1",
                    box_id="501",
                    params=(
                        rulebox.RuleBoxParam(
                            "Mode",
                            "mode",
                            "select",
                            "Text After",
                            ("First", "Text After"),
                        ),
                    ),
                ),
                _make_box(
                    attribute="Inter2",
                    stage="intermediate",
                    order=1,
                    display_title="Box I2",
                    box_id="502",
                ),
            ],
        )
        r2 = ChannelResult(
            selection=make_selection(
                "600",
                project_id="p2",
                project_name="Proj B",
                site_id="200",
                site_name="Site B",
                channel_name="Feed B",
            ),
            rows=[["Imp", "Rule", "InterB", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    attribute="InterB",
                    stage="intermediate",
                    order=1,
                    display_title="Box B",
                    box_id="601",
                )
            ],
        )
        empty = ChannelResult(
            selection=make_selection("700", channel_name="Feed Empty"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
        )
        failed = ChannelResult(
            selection=make_selection("800", channel_name="Feed Failed"),
            error="boom",
            ruleboxes=[_make_box(box_id="801")],
        )

        paths = reporter.write_reports([r1, r2, empty, failed], self.tmp)
        summary = paths[-1]
        self.assertEqual(len(paths), 4)  # 3 channel reports + summary
        self.assertEqual(summary.parent, self.tmp)
        self.assertTrue(summary.exists())

        wb = load_workbook(summary)
        self.assertEqual(wb.sheetnames, ["Ruleboxes"])
        ws = wb["Ruleboxes"]
        self.assertEqual(
            [ws.cell(1, c).value for c in range(1, 21)],
            reporter.RULEBOX_SUMMARY_HEADERS,
        )
        self.assertEqual(ws.max_row, 4)
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws.auto_filter.ref, "A1:T4")

        row2 = [ws.cell(2, c).value for c in range(1, 21)]
        self.assertEqual(
            row2[:10],
            [
                "Proj A",
                "p1",
                "Site A",
                "100",
                "Feed A",
                "500",
                3,
                "Export",
                "ExpAttr1",
                2,
            ],
        )
        self.assertEqual(row2[10], "Box E1")  # Rulebox Title
        self.assertEqual(row2[11], "Append value")  # Description
        self.assertEqual(
            row2[12], "Box E1\nMode: Text After"
        )  # Detailed Rulebox
        self.assertEqual(
            [
                ws.cell(1, c).value
                for c in (11, 12, 13)
            ],
            ["Rulebox Title", "Description", "Detailed Rulebox"],
        )
        row3 = [ws.cell(3, c).value for c in range(1, 10)]
        self.assertEqual(
            row3,
            [
                "Proj A",
                "p1",
                "Site A",
                "100",
                "Feed A",
                "500",
                4,
                "Intermediate",
                "Inter2",
            ],
        )
        row4 = [ws.cell(4, c).value for c in range(1, 10)]
        self.assertEqual(
            row4,
            [
                "Proj B",
                "p2",
                "Site B",
                "200",
                "Feed B",
                "600",
                3,
                "Intermediate",
                "InterB",
            ],
        )
        for col in reporter._RULEBOX_SUMMARY_WRAP_COLS:
            self.assertTrue(ws.cell(2, col).alignment.wrap_text)
        self.assertFalse(ws.cell(2, 3).alignment.wrap_text)
        self.assertFalse(ws.cell(2, 10).alignment.wrap_text)

    def test_summary_formula_like_values_are_text(self) -> None:
        result = ChannelResult(
            selection=make_selection(
                "500", project_name="=1+1", channel_name="=2+2"
            ),
            rows=[["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Src"]],
            has_export=True,
            ruleboxes=[_make_box(display_title="=SUM(1)")],
        )
        paths = reporter.write_reports([result], self.tmp)
        wb = load_workbook(paths[-1], data_only=False)
        ws = wb["Ruleboxes"]
        for col, expected in (
            (1, "=1+1"),
            (5, "=2+2"),
            (11, "=SUM(1)"),
            (13, "=SUM(1)"),
        ):
            cell = ws.cell(2, col)
            self.assertEqual(cell.value, expected)
            self.assertEqual(cell.data_type, "s")

    def test_no_summary_without_ruleboxes(self) -> None:
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
        )
        paths = reporter.write_reports([result], self.tmp)
        self.assertEqual(len(paths), 1)
        self.assertFalse(any(p.parent == self.tmp for p in paths))

    def test_summary_streamed_row_height_and_styles(self) -> None:
        box = _make_box(
            attribute="Inter",
            stage="intermediate",
            display_title="Box Title",
            description="Some description text " * 6,
            params=(
                rulebox.RuleBoxParam("Mode", "mode", "select", "Text After"),
                rulebox.RuleBoxParam("Template", "template", "textarea", "a\nb\nc"),
            ),
        )
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[box],
        )
        paths = reporter.write_reports([result], self.tmp, workers=1)
        wb = load_workbook(paths[-1])
        ws = wb["Ruleboxes"]
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws.auto_filter.ref, "A1:T2")
        self.assertEqual(
            ws.row_dimensions[1].height, reporter.ROW_HEIGHT_HEADER
        )
        title, description, detailed = reporter._rulebox_display(box)
        self.assertEqual(
            ws.row_dimensions[2].height,
            reporter._rulebox_row_height(title, description, detailed),
        )
        header = ws.cell(1, 1)
        self.assertTrue(header.font.bold)
        self.assertTrue(str(header.fill.start_color.rgb).endswith("1F4E78"))
        self.assertTrue(header.alignment.wrap_text)
        self.assertEqual(header.border.left.style, "thin")
        # Wrap alignment follows the fixed wrap columns after reloading.
        self.assertTrue(ws.cell(2, 13).alignment.wrap_text)
        self.assertFalse(ws.cell(2, 8).alignment.wrap_text)
        self.assertEqual(ws.cell(2, 1).border.bottom.style, "thin")


class WriteWorkersTests(unittest.TestCase):
    def test_resolve_write_workers(self) -> None:
        self.assertEqual(reporter._resolve_write_workers(4, 1), 1)
        self.assertEqual(reporter._resolve_write_workers(1, 5), 1)
        self.assertEqual(reporter._resolve_write_workers(99, 3), 3)
        self.assertGreaterEqual(reporter._resolve_write_workers(-1, 4), 1)
        with mock.patch.object(reporter, "_report", {"write_workers": 2}):
            self.assertEqual(reporter._resolve_write_workers(None, 4), 2)
        with mock.patch.object(reporter, "_report", {}):
            self.assertGreaterEqual(reporter._resolve_write_workers(None, 3), 1)

    def test_parallel_write_matches_serial_and_keeps_order(self) -> None:
        results = []
        for i in range(3):
            results.append(
                ChannelResult(
                    selection=make_selection(
                        str(500 + i),
                        project_name="Proj",
                        channel_name=f"Feed {i}",
                    ),
                    rows=[["Imp", "R", "Inter", "Main Source"]],
                    has_export=False,
                    ruleboxes=[
                        _make_box(
                            attribute="Inter",
                            stage="intermediate",
                            display_title=f"Box {i}",
                            box_id=str(600 + i),
                        )
                    ],
                )
            )
        serial_dir = self._tmp("serial")
        parallel_dir = self._tmp("parallel")
        serial = reporter.write_reports(results, serial_dir, workers=1)
        parallel = reporter.write_reports(results, parallel_dir, workers=2)
        self.assertEqual(len(serial), 4)
        self.assertEqual(len(parallel), 4)
        self.assertEqual(
            [p.relative_to(serial_dir).as_posix().split("__")[0] for p in serial],
            [p.relative_to(parallel_dir).as_posix().split("__")[0] for p in parallel],
        )
        for serial_path, parallel_path in zip(serial, parallel):
            serial_wb = load_workbook(serial_path, data_only=False)
            parallel_wb = load_workbook(parallel_path, data_only=False)
            self.assertEqual(serial_wb.sheetnames, parallel_wb.sheetnames)
            for name in serial_wb.sheetnames:
                serial_ws = serial_wb[name]
                parallel_ws = parallel_wb[name]
                self.assertEqual(
                    (serial_ws.max_row, serial_ws.max_column),
                    (parallel_ws.max_row, parallel_ws.max_column),
                )
                for row in range(1, serial_ws.max_row + 1):
                    for col in range(1, serial_ws.max_column + 1):
                        self.assertEqual(
                            serial_ws.cell(row, col).value,
                            parallel_ws.cell(row, col).value,
                        )

    def _tmp(self, name: str) -> Path:
        path = Path(tempfile.mkdtemp(prefix=f"amg_parallel_{name}_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(path, ignore_errors=True))
        return path


if __name__ == "__main__":
    unittest.main()
