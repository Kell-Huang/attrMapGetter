from __future__ import annotations

import contextlib
import io
import re
import tempfile
import threading
import unittest
import zipfile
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

    def test_format_db_list_param_uses_resolved_name(self) -> None:
        resolved = _make_box(
            params=(
                rulebox.RuleBoxParam(
                    "Negative Blacklist",
                    "list",
                    "select",
                    "Own_Factory_SKU",
                    (),
                    db_list="blacklist",
                ),
                rulebox.RuleBoxParam("Skip Priority", "skipPriority", "text", "20"),
            )
        )
        self.assertEqual(
            reporter._format_rulebox_params(resolved),
            "Negative Blacklist: Own_Factory_SKU\nSkip Priority: 20",
        )
        fallback = _make_box(
            params=(
                rulebox.RuleBoxParam(
                    "Negative Blacklist",
                    "list",
                    "select",
                    "90156",
                    (),
                    db_list="blacklist",
                ),
            )
        )
        self.assertEqual(
            reporter._format_rulebox_params(fallback),
            "Negative Blacklist: 90156",
        )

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

    def test_clip_excel_text_reports_omitted_count_and_english_warning(self) -> None:
        self.assertEqual(reporter._clip_excel_text(None), (None, 0))
        self.assertEqual(reporter._clip_excel_text(5), (5, 0))
        self.assertEqual(reporter._clip_excel_text("ok"), ("ok", 0))
        self.assertEqual(
            reporter._clip_excel_text("a\x00b\x0b"), ("ab", 0)
        )
        long_text = "x" * 40000
        clipped, omitted = reporter._clip_excel_text(long_text)
        self.assertIsInstance(clipped, str)
        self.assertGreater(omitted, 0)
        self.assertLessEqual(len(clipped), reporter._EXCEL_CELL_MAX)
        first_line = clipped.split("\n", 1)[0]
        self.assertTrue(first_line.startswith("⚠ TRUNCATED:"))
        self.assertIn("Excel cell limit is 32,767 chars", first_line)
        self.assertIn("original 40,000 chars", first_line)
        self.assertIn(f"omitted {omitted:,}", first_line)
        self.assertNotIn("截断", first_line)
        self.assertIn(f"… [truncated {omitted} chars]", clipped)
        # The kept head stays next to the warning line after the newline.
        body = clipped.split("\n", 1)[1]
        self.assertTrue(body.startswith("x" * 100))
        # Kept length + omitted matches the original post-sanitize length.
        self.assertEqual(len(clipped.split("\n", 1)[1].split("\n… [truncated")[0]) + omitted, 40000)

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


class TruncationWarningTests(unittest.TestCase):
    def test_main_sheet_truncated_detail_warns_lists_titles_and_highlights(self):
        huge = "x" * 40000
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp1", "IntTitle", "InterA", "Src1"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    order=1,
                    display_title="First Box",
                    params=(
                        rulebox.RuleBoxParam("Value", "value", "text", huge),
                    ),
                ),
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    order=2,
                    display_title="Second Box",
                    box_id="502",
                    paused=True,
                ),
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    order=3,
                    display_title="Third Box",
                    box_id="503",
                ),
            ],
        )
        stats = reporter._TruncationStats()
        wb = Workbook()
        ws = wb.active
        reporter._write_channel_block(ws, 1, result, stats=stats)
        cell = ws.cell(3, 3)
        self.assertLessEqual(len(cell.value), reporter._EXCEL_CELL_MAX)
        self.assertTrue(cell.value.startswith("⚠ TRUNCATED:"))
        first_line = cell.value.split("\n", 1)[0]
        self.assertIn(
            "Ruleboxes in this cell: 1.First Box | "
            "2.Second Box(🚫Paused) | 3.Third Box",
            first_line,
        )
        self.assertNotIn("截断", first_line)
        # The clipped body keeps the first title and its parameters right
        # after the warning line.
        body = cell.value.split("\n", 1)[1]
        self.assertTrue(body.startswith("1.First Box\nValue: "))
        # Highlighted with the existing connection-warning colours.
        self.assertEqual(cell.fill.fill_type, "solid")
        self.assertTrue(str(cell.fill.start_color.rgb).endswith("FFF2CC"))
        self.assertTrue(str(cell.font.color.rgb).endswith("7F6000"))
        self.assertTrue(cell.alignment.wrap_text)
        # Stats count the cell and record the worst attribute.
        self.assertEqual(stats.cells, 1)
        self.assertGreater(stats.max_omitted, 0)
        self.assertEqual(stats.worst_label, "Intermediate / InterA")
        self.assertIn(f"omitted {stats.max_omitted:,}", first_line)

    def test_ruleboxes_sheet_keeps_title_column_and_highlights_detail(self):
        huge = "y" * 40000
        box = _make_box(
            stage="intermediate",
            attribute="InterA",
            display_title="Long Box Title",
            description="Short description",
            params=(rulebox.RuleBoxParam("Value", "value", "text", huge),),
        )
        result = ChannelResult(
            selection=make_selection("500"),
            rows=[["Imp1", "IntTitle", "InterA", "Src1"]],
            has_export=False,
            ruleboxes=[box],
        )
        stats = reporter._TruncationStats()
        wb = Workbook()
        reporter._write_ruleboxes_sheet(wb, result, [box], stats=stats)
        ws = wb["Ruleboxes"]
        title_cell = ws.cell(2, 5)
        self.assertEqual(title_cell.value, "Long Box Title")
        self.assertNotIn("TRUNCATED", title_cell.value)
        self.assertNotEqual(title_cell.fill.fill_type, "solid")
        self.assertEqual(ws.cell(2, 6).value, "Short description")
        detail_cell = ws.cell(2, 7)
        self.assertLessEqual(len(detail_cell.value), reporter._EXCEL_CELL_MAX)
        self.assertTrue(detail_cell.value.startswith("⚠ TRUNCATED:"))
        self.assertIn("Long Box Title", detail_cell.value)
        self.assertEqual(detail_cell.fill.fill_type, "solid")
        self.assertTrue(
            str(detail_cell.fill.start_color.rgb).endswith("FFF2CC")
        )
        self.assertTrue(str(detail_cell.font.color.rgb).endswith("7F6000"))
        self.assertTrue(detail_cell.alignment.wrap_text)
        self.assertEqual(stats.cells, 1)
        self.assertEqual(stats.worst_label, "Intermediate / InterA")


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


class ListParamCompactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_list_params_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )

    @staticmethod
    def _values(count: int, start: int = 100000) -> list[str]:
        return [str(start + i * 7) for i in range(count)]

    def test_long_list_param_compacts_to_first_ten(self) -> None:
        values = self._values(120)
        raw = "\r\n".join(values)
        normalized = "\n".join(values)
        box = _make_box(
            params=(
                rulebox.RuleBoxParam("", "search", "textarea", raw),
                rulebox.RuleBoxParam("Value", "value", "text", "out"),
            )
        )
        text = reporter._format_rulebox_params(box)
        lines = text.split("\n")
        self.assertEqual(
            lines[0], f"search: 120 values, {len(normalized):,} chars"
        )
        self.assertEqual(
            lines[1], f"List Ref: {reporter._list_ref(normalized)}"
        )
        self.assertEqual(
            lines[2], 'Full list: sheet "Rulebox Lists"'
        )
        self.assertEqual(
            lines[3],
            "first 10: " + ", ".join(values[:10]) + ", … (+110 more)",
        )
        self.assertEqual(lines[4], "Value: out")
        self.assertNotIn("Rulebox Lists__", text)
        self.assertNotIn(values[10], text)

        cfg = reporter._list_config()
        self.assertEqual(cfg.sheet_name, "Rulebox Lists")
        self.assertEqual(cfg.min_values, 100)
        self.assertEqual(cfg.min_chars, 5000)
        self.assertEqual(cfg.preview_values, 10)
        self.assertEqual(cfg.preview_max_chars, 500)

        # Boundary: 100 values stay inline, 101 values compact.
        inline_raw = "\n".join(self._values(100))
        inline_box = _make_box(
            params=(
                rulebox.RuleBoxParam("", "search", "textarea", inline_raw),
            )
        )
        self.assertEqual(
            reporter._format_rulebox_params(inline_box),
            f"search:\n{inline_raw}",
        )
        self.assertFalse(
            reporter._is_compact_list_param("search", inline_raw)
        )
        for name in ("search", "input", "search_values"):
            self.assertTrue(
                reporter._is_compact_list_param(
                    name, "\n".join(self._values(101))
                )
            )
        self.assertFalse(
            reporter._is_compact_list_param(
                "template", "\n".join(self._values(101))
            )
        )
        # Few values but long text (> 5000 chars) also compact.
        long_text = "\n".join("X" * 90 + str(i) for i in range(60))
        self.assertGreater(len(long_text), cfg.min_chars)
        self.assertTrue(reporter._is_compact_list_param("input", long_text))

    def test_preview_clips_long_values_without_reference_line(self) -> None:
        cfg = reporter._list_config()
        raw = "\n".join("X" * 700 + str(i) for i in range(8))
        self.assertGreater(len(raw), cfg.min_chars)
        box = _make_box(
            params=(
                rulebox.RuleBoxParam("", "search_values", "textarea", raw),
            )
        )
        text = reporter._format_rulebox_params(box)
        lines = text.split("\n")
        self.assertEqual(
            lines[0], f"search_values: 8 values, {len(raw):,} chars"
        )
        self.assertEqual(lines[1], f"List Ref: {reporter._list_ref(raw)}")
        self.assertEqual(lines[2], 'Full list: sheet "Rulebox Lists"')
        self.assertTrue(lines[3].startswith("values: "))
        self.assertTrue(lines[3].endswith("…"))
        self.assertNotIn("(+", lines[3])
        self.assertLessEqual(
            len(lines[3]),
            len("values: ") + cfg.preview_max_chars,
        )
        self.assertEqual(len(lines), 4)
        self.assertNotIn("Rulebox Lists__", text)

    def test_compact_list_full_list_location_hints(self) -> None:
        raw = "\n".join(self._values(120))
        export_box = _make_box(
            stage="export",
            params=(rulebox.RuleBoxParam("", "search", "textarea", raw),),
        )
        inter_box = _make_box(
            stage="intermediate",
            attribute="Inter",
            params=(rulebox.RuleBoxParam("", "search", "textarea", raw),),
        )
        # Without a known shared workbook the intermediate hint is omitted.
        self.assertNotIn(
            "Full list:", reporter._format_rulebox_params(inter_box)
        )
        targets = reporter._ListTargets(
            shared_file="Rulebox Lists__20261220_220101.xlsx",
            export_sheet="Rulebox Lists",
        )
        export_lines = reporter._format_rulebox_params(
            export_box, targets=targets
        ).split("\n")
        self.assertEqual(
            export_lines[1:3],
            [
                f"List Ref: {reporter._list_ref(raw)}",
                'Full list: sheet "Rulebox Lists"',
            ],
        )
        self.assertNotIn("20261220_220101", "\n".join(export_lines))
        inter_lines = reporter._format_rulebox_params(
            inter_box, targets=targets
        ).split("\n")
        self.assertEqual(
            inter_lines[2],
            'Full list: Rulebox Lists__20261220_220101.xlsx, '
            'sheet "Rulebox Lists"',
        )
        self.assertTrue(inter_lines[3].startswith("first 10: "))
        # A custom sheet name is used both for the shared file's sheet and
        # for the export hint (default targets).
        custom = dict(reporter._report)
        custom["rulebox_lists"] = {
            "sheet_name": "Custom Lists",
            "param_names": ["search"],
            "min_values": 25,
            "min_chars": 0,
        }
        with mock.patch.object(reporter, "_report", custom):
            cfg = reporter._list_config()
            self.assertEqual(
                reporter._format_rulebox_params(
                    inter_box,
                    cfg=cfg,
                    targets=reporter._ListTargets(
                        shared_file="Custom Lists__1.xlsx"
                    ),
                ).split("\n")[2],
                'Full list: Custom Lists__1.xlsx, sheet "Custom Lists"',
            )
            self.assertEqual(
                reporter._format_rulebox_params(
                    export_box, cfg=cfg
                ).split("\n")[2],
                'Full list: sheet "Custom Lists"',
            )

    def test_list_settings_override_and_fallbacks(self) -> None:
        values = self._values(30)
        raw = "\n".join(values)
        custom = dict(reporter._report)
        custom["rulebox_lists"] = {
            "sheet_name": "Custom Lists",
            "param_names": "search",
            "min_values": 25,
            "min_chars": 0,
            "preview_values": 5,
            "preview_max_chars": 20,
        }
        with mock.patch.object(reporter, "_report", custom):
            cfg = reporter._list_config()
            self.assertEqual(cfg.sheet_name, "Custom Lists")
            self.assertEqual(cfg.param_names, frozenset({"search"}))
            self.assertEqual(cfg.min_values, 25)
            self.assertEqual(cfg.min_chars, 0)
            self.assertTrue(reporter._is_compact_list_param("search", raw))
            self.assertFalse(reporter._is_compact_list_param("input", raw))
            # min_chars 0 disables the character-length guard.
            long_few = "\n".join("Y" * 200 + str(i) for i in range(4))
            self.assertFalse(
                reporter._is_compact_list_param("search", long_few)
            )
            box = _make_box(
                params=(
                    rulebox.RuleBoxParam("", "search", "textarea", raw),
                )
            )
            text = reporter._format_rulebox_params(box)
            lines = text.split("\n")
            self.assertTrue(lines[0].startswith("search: 30 values, "))
            self.assertEqual(lines[1], f"List Ref: {reporter._list_ref(raw)}")
            self.assertEqual(lines[2], 'Full list: sheet "Custom Lists"')
            self.assertTrue(lines[3].startswith("first 5: "))
            self.assertTrue(lines[3].endswith(", … (+25 more)"))
            preview = lines[3][len("first 5: "): -len(", … (+25 more)")]
            self.assertLessEqual(len(preview), 20)
            self.assertTrue(preview.endswith("…"))

        # Invalid numeric values fall back to defaults; a missing
        # rulebox_lists mapping also uses the defaults.
        broken = dict(reporter._report)
        broken["rulebox_lists"] = {
            "min_values": "oops",
            "min_chars": -5,
            "param_names": [],
        }
        with mock.patch.object(reporter, "_report", broken):
            cfg = reporter._list_config()
            self.assertEqual(cfg.min_values, 100)
            self.assertEqual(cfg.min_chars, 0)
            self.assertEqual(cfg.sheet_name, "Rulebox Lists")
            self.assertEqual(
                cfg.param_names, frozenset({"search", "input", "search_values"})
            )
        bare = dict(reporter._report)
        bare.pop("rulebox_lists", None)
        with mock.patch.object(reporter, "_report", bare):
            cfg = reporter._list_config()
            self.assertEqual(cfg.min_values, 100)
            self.assertEqual(cfg.min_chars, 5000)
            self.assertEqual(cfg.preview_values, 10)
            self.assertEqual(cfg.preview_max_chars, 500)

    def test_write_reports_writes_feed_rulebox_lists_sheet(self) -> None:
        values = self._values(120)
        raw = "\n".join(values)
        ref = reporter._list_ref(raw)
        r1 = ChannelResult(
            selection=make_selection(
                "500",
                project_name="Proj",
                site_name="Shop A",
                channel_name="Feed One",
            ),
            rows=[
                ["Imp1", "IntTitle", "InterA", "ExpTitle", "ExpAttr", "Src1"]
            ],
            has_export=True,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    order=1,
                    display_title="First Box",
                    box_id="601",
                    pid="p601",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "search", "textarea", raw
                        ),
                    ),
                ),
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    order=2,
                    display_title="Second Box",
                    box_id="602",
                    pid="p602",
                ),
                _make_box(
                    stage="intermediate",
                    attribute="InterA",
                    order=1,
                    display_title="Inter Box",
                    box_id="603",
                    pid="p603",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "search", "textarea", raw
                        ),
                    ),
                ),
            ],
        )
        r2 = ChannelResult(
            selection=make_selection(
                "501",
                project_name="Proj",
                site_name="Shop A",
                channel_name="Feed Two",
            ),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    order=3,
                    display_title="Other Box",
                    box_id="701",
                    pid="p701",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "input", "textarea", raw
                        ),
                    ),
                )
            ],
        )
        messages: list[str] = []
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(
                [r1, r2], self.tmp, workers=1, on_warning=messages.append
            )
        self.assertEqual(len(paths), 4)
        self.assertEqual(messages, [])
        p1, p2, shared_path, summary_path = paths

        # No txt sidecar folders anywhere.
        self.assertEqual(list(self.tmp.rglob("*_rulebox_lists")), [])

        # Feed One: main, Allow Column Filter, Ruleboxes, Rulebox Lists.
        wb1 = load_workbook(p1)
        self.assertEqual(
            wb1.sheetnames,
            ["Feed One", "Allow Column Filter", "Ruleboxes", "Rulebox Lists"],
        )
        list_ws = wb1["Rulebox Lists"]
        self.assertEqual(
            [c.value for c in list_ws[1]],
            [
                "List Ref",
                "Param",
                "Stage",
                "Attribute",
                "Order",
                "Rulebox",
                "Box ID",
                "PID",
                "Index",
                "Value",
            ],
        )
        # Only the feed's own export-stage list stays here; the
        # intermediate box moved to the shared site workbook.
        self.assertEqual(list_ws.max_row, 1 + 120)
        self.assertEqual(
            [c.value for c in list_ws[2]],
            [
                ref,
                "search",
                "Export",
                "ExpAttr",
                1,
                "First Box",
                "601",
                "p601",
                1,
                values[0],
            ],
        )
        self.assertEqual(list_ws.cell(121, 9).value, 120)
        self.assertEqual(list_ws.cell(121, 10).value, values[-1])
        self.assertNotIn(
            "Intermediate",
            {list_ws.cell(r, 3).value for r in range(2, list_ws.max_row + 1)},
        )
        self.assertEqual(list_ws.freeze_panes, "A2")
        self.assertEqual(list_ws.auto_filter.ref, "A1:J121")

        # Main sheet: compact preview + List Ref + Full list hint; export
        # lists name only the sheet, intermediate lists name the shared
        # site workbook as well.
        ws1 = wb1[wb1.sheetnames[0]]
        exp_cell = ws1.cell(3, 6)
        self.assertIn("1.First Box\n", exp_cell.value)
        self.assertIn(
            f"search: 120 values, {len(raw):,} chars", exp_cell.value
        )
        self.assertIn(f"List Ref: {ref}", exp_cell.value)
        self.assertIn(
            f'List Ref: {ref}\nFull list: sheet "Rulebox Lists"',
            exp_cell.value,
        )
        self.assertNotIn(shared_path.name, exp_cell.value)
        self.assertIn(
            "first 10: " + ", ".join(values[:10]), exp_cell.value
        )
        self.assertIn("… (+110 more)", exp_cell.value)
        self.assertIn("\n\n2.Second Box", exp_cell.value)
        self.assertNotIn("TRUNCATED", exp_cell.value)
        self.assertNotEqual(exp_cell.fill.fill_type, "solid")
        inter_cell = ws1.cell(3, 3)
        self.assertIn("Inter Box", inter_cell.value)
        self.assertIn(
            f"search: 120 values, {len(raw):,} chars", inter_cell.value
        )
        self.assertIn(f"List Ref: {ref}", inter_cell.value)
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
            inter_cell.value,
        )
        self.assertNotIn("TRUNCATED", inter_cell.value)
        self.assertNotEqual(inter_cell.fill.fill_type, "solid")

        # Ruleboxes sheet uses the same compact block with List Ref and
        # Full list hint.
        rb_ws = wb1["Ruleboxes"]
        rb_details = [rb_ws.cell(r, 7).value for r in (2, 3, 4)]
        self.assertIn(
            f"search: 120 values, {len(raw):,} chars", rb_details[0]
        )
        self.assertIn(f"List Ref: {ref}", rb_details[0])
        self.assertIn('Full list: sheet "Rulebox Lists"', rb_details[0])
        self.assertNotIn(shared_path.name, rb_details[0])
        self.assertEqual(rb_details[1], "Second Box")
        self.assertIn(
            f"search: 120 values, {len(raw):,} chars", rb_details[2]
        )
        self.assertIn(f"List Ref: {ref}", rb_details[2])
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
            rb_details[2],
        )

        # Feed Two (no export): no Allow Column Filter, and no Rulebox
        # Lists sheet because its only long list is intermediate-stage.
        wb2 = load_workbook(p2)
        self.assertEqual(wb2.sheetnames, ["Feed Two", "Ruleboxes"])
        feed2_inter = wb2["Feed Two"].cell(3, 3).value
        self.assertIn("Other Box", feed2_inter)
        self.assertIn(f"List Ref: {ref}", feed2_inter)
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
            feed2_inter,
        )

        # Shared intermediate workbook: one copy per site in the site
        # folder, one block per distinct intermediate usage.
        self.assertEqual(shared_path.parent, self.tmp / "Proj" / "Shop A")
        self.assertRegex(
            shared_path.name, r"^Rulebox Lists__\d{8}_\d{6}\.xlsx$"
        )
        shared_wb = load_workbook(shared_path)
        self.assertEqual(shared_wb.sheetnames, ["Rulebox Lists"])
        shared_ws = shared_wb["Rulebox Lists"]
        self.assertEqual(
            [c.value for c in shared_ws[1]],
            [
                "List Ref",
                "Param",
                "Stage",
                "Attribute",
                "Order",
                "Rulebox",
                "Box ID",
                "PID",
                "Index",
                "Value",
            ],
        )
        self.assertEqual(shared_ws.max_row, 1 + 240)
        self.assertEqual(
            [c.value for c in shared_ws[2]],
            [
                ref,
                "search",
                "Intermediate",
                "InterA",
                1,
                "Inter Box",
                "603",
                "p603",
                1,
                values[0],
            ],
        )
        self.assertEqual(shared_ws.cell(121, 9).value, 120)
        self.assertEqual(shared_ws.cell(121, 10).value, values[-1])
        self.assertEqual(
            [c.value for c in shared_ws[122]],
            [
                ref,
                "input",
                "Intermediate",
                "Inter",
                3,
                "Other Box",
                "701",
                "p701",
                1,
                values[0],
            ],
        )
        self.assertEqual(shared_ws.cell(241, 9).value, 120)
        self.assertEqual(shared_ws.cell(241, 10).value, values[-1])
        self.assertEqual(shared_ws.freeze_panes, "A2")
        self.assertEqual(shared_ws.auto_filter.ref, "A1:J241")

        # Summary: compact previews with List Ref and Full list hints;
        # export hints name only the sheet, intermediate hints name the
        # shared site workbook.
        summary_wb = load_workbook(summary_path)
        self.assertEqual(summary_wb.sheetnames, ["Ruleboxes"])
        summary_ws = summary_wb["Ruleboxes"]
        summary_details = [
            summary_ws.cell(r, 13).value or "" for r in range(2, 6)
        ]
        # Rows: Feed One First Box (export), Second Box (no long list),
        # Inter Box (intermediate), Feed Two Other Box (intermediate).
        self.assertEqual(summary_details[1], "Second Box")
        self.assertIn("first 10: ", summary_details[0])
        self.assertIn(f"List Ref: {ref}", summary_details[0])
        self.assertIn(
            'Full list: sheet "Rulebox Lists"', summary_details[0]
        )
        self.assertNotIn(shared_path.name, summary_details[0])
        for cell_text in summary_details[2:4]:
            self.assertIn("first 10: ", cell_text)
            self.assertIn(f"List Ref: {ref}", cell_text)
            self.assertIn(
                f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
                cell_text,
            )

    def test_custom_settings_sheet_name_and_thresholds(self) -> None:
        values = self._values(26)
        raw = "\n".join(values)
        custom = dict(reporter._report)
        custom["rulebox_lists"] = {
            "sheet_name": "Custom Lists",
            "param_names": ["search"],
            "min_values": 25,
            "min_chars": 0,
            "preview_values": 3,
            "preview_max_chars": 30,
        }
        result = ChannelResult(
            selection=make_selection("500", channel_name="Feed Custom"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "search", "textarea", raw
                        ),
                    ),
                )
            ],
        )
        with mock.patch.object(reporter, "_report", custom):
            # Serial, in-process run so the patched settings apply to the
            # sheet name and thresholds end-to-end.
            with contextlib.redirect_stdout(io.StringIO()):
                paths = reporter.write_reports([result], self.tmp, workers=1)
        self.assertEqual(list(self.tmp.rglob("*_rulebox_lists")), [])
        self.assertEqual(len(paths), 3)
        feed_path, shared_path, summary_path = paths
        wb = load_workbook(feed_path)
        self.assertEqual(wb.sheetnames, ["Feed Custom", "Ruleboxes"])
        self.assertEqual(
            shared_path.parent, self.tmp / "Project" / "Site"
        )
        self.assertRegex(
            shared_path.name, r"^Custom Lists__\d{8}_\d{6}\.xlsx$"
        )
        shared_wb = load_workbook(shared_path)
        self.assertEqual(shared_wb.sheetnames, ["Custom Lists"])
        list_ws = shared_wb["Custom Lists"]
        self.assertEqual(list_ws.max_row, 27)
        self.assertEqual(list_ws.cell(2, 1).value, reporter._list_ref(raw))
        cell = wb["Feed Custom"].cell(3, 3).value
        self.assertIn("search: 26 values, ", cell)
        self.assertIn(f"List Ref: {reporter._list_ref(raw)}", cell)
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Custom Lists"', cell
        )
        self.assertIn("first 3: ", cell)
        self.assertIn("… (+23 more)", cell)
        summary_cell = (
            load_workbook(summary_path)["Ruleboxes"].cell(2, 13).value
        )
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Custom Lists"',
            summary_cell,
        )

    def test_list_sheet_keeps_formula_like_values_as_text(self) -> None:
        values = ["=1+1"] + self._values(100)
        raw = "\n".join(values)
        result = ChannelResult(
            selection=make_selection("500", channel_name="Feed Formula"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "input", "textarea", raw
                        ),
                    ),
                )
            ],
        )
        paths = reporter.write_reports([result], self.tmp, workers=1)
        wb = load_workbook(paths[0])
        self.assertEqual(
            wb.sheetnames, ["Feed Formula", "Ruleboxes", "Rulebox Lists"]
        )
        list_ws = wb["Rulebox Lists"]
        self.assertEqual(list_ws.max_row, 102)
        cell = list_ws.cell(2, 10)
        self.assertEqual(cell.value, "=1+1")
        self.assertEqual(cell.data_type, "s")
        self.assertEqual(list_ws.cell(2, 9).value, 1)

    def test_shared_list_sheet_keeps_formula_like_values_as_text(self) -> None:
        values = ["=1+1"] + self._values(100)
        raw = "\n".join(values)
        result = ChannelResult(
            selection=make_selection("500", channel_name="Feed Formula"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "input", "textarea", raw
                        ),
                    ),
                )
            ],
        )
        paths = reporter.write_reports([result], self.tmp, workers=1)
        shared_wb = load_workbook(paths[1])
        list_ws = shared_wb["Rulebox Lists"]
        self.assertEqual(list_ws.max_row, 102)
        cell = list_ws.cell(2, 10)
        self.assertEqual(cell.value, "=1+1")
        self.assertEqual(cell.data_type, "s")
        self.assertEqual(list_ws.cell(2, 9).value, 1)

    def test_shared_intermediate_lists_dedupe_and_site_separation(
        self,
    ) -> None:
        raw_a = "\n".join(self._values(120, start=100000))
        raw_export = "\n".join(self._values(110, start=500000))
        raw_b = "\n".join(self._values(130, start=900000))
        site_a_box = dict(
            stage="intermediate",
            attribute="InterA",
            order=1,
            display_title="Shared Box",
            box_id="603",
            pid="p603",
        )

        def make_feed(cid, site_id, site_name, name, boxes, has_export=False):
            rows = (
                [["Imp", "IntTitle", "InterA", "ExpTitle", "ExpAttr", "Src"]]
                if has_export
                else [["Imp", "Rule", "Inter", "Main Source"]]
            )
            return ChannelResult(
                selection=make_selection(
                    cid,
                    project_id="proj",
                    project_name="Proj",
                    site_id=site_id,
                    site_name=site_name,
                    channel_name=name,
                ),
                rows=rows,
                has_export=has_export,
                ruleboxes=boxes,
            )

        shared_box = _make_box(
            **site_a_box,
            params=(
                rulebox.RuleBoxParam("", "search", "textarea", raw_a),
            ),
        )
        results = [
            make_feed(
                "501",
                "100",
                "Shop A",
                "Feed A1",
                [
                    shared_box,
                    _make_box(
                        stage="export",
                        attribute="ExpAttr",
                        display_title="Export Box",
                        box_id="604",
                        pid="p604",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "search", "textarea", raw_export
                            ),
                        ),
                    ),
                ],
                has_export=True,
            ),
            # Same intermediate rulebox/list as Feed A1: stored once per site.
            make_feed(
                "502",
                "100",
                "Shop A",
                "Feed A2",
                [
                    _make_box(
                        **site_a_box,
                        params=(
                            rulebox.RuleBoxParam(
                                "", "search", "textarea", raw_a
                            ),
                        ),
                    )
                ],
            ),
            make_feed(
                "503",
                "200",
                "Shop B",
                "Feed B1",
                [
                    _make_box(
                        stage="intermediate",
                        attribute="InterB",
                        display_title="Site B Box",
                        box_id="701",
                        pid="p701",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "input", "textarea", raw_b
                            ),
                        ),
                    )
                ],
            ),
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(results, self.tmp, workers=1)
        self.assertEqual(len(paths), 6)  # 3 feeds + 2 site lists + summary
        feed_paths, shared_paths, summary_path = (
            paths[:3],
            paths[3:5],
            paths[5],
        )
        self.assertEqual(summary_path.parent, self.tmp)
        self.assertTrue(
            summary_path.name.startswith("Ruleboxes_summary__")
        )

        wb_a1 = load_workbook(feed_paths[0])
        self.assertEqual(
            wb_a1.sheetnames,
            ["Feed A1", "Allow Column Filter", "Ruleboxes", "Rulebox Lists"],
        )
        self.assertEqual(wb_a1["Rulebox Lists"].max_row, 1 + 110)
        self.assertEqual(
            {wb_a1["Rulebox Lists"].cell(r, 3).value for r in range(2, 112)},
            {"Export"},
        )
        wb_a2 = load_workbook(feed_paths[1])
        self.assertEqual(wb_a2.sheetnames, ["Feed A2", "Ruleboxes"])
        wb_b1 = load_workbook(feed_paths[2])
        self.assertEqual(wb_b1.sheetnames, ["Feed B1", "Ruleboxes"])

        shared_a, shared_b = shared_paths
        self.assertEqual(shared_a.parent, self.tmp / "Proj" / "Shop A")
        self.assertEqual(shared_b.parent, self.tmp / "Proj" / "Shop B")
        self.assertRegex(
            shared_a.name, r"^Rulebox Lists__\d{8}_\d{6}\.xlsx$"
        )
        # Full list hints: intermediate lists name the site's shared
        # workbook, export lists name only the feed workbook's sheet.
        self.assertIn(
            f'Full list: {shared_a.name}, sheet "Rulebox Lists"',
            wb_a1["Feed A1"].cell(3, 3).value,
        )
        self.assertIn(
            'Full list: sheet "Rulebox Lists"',
            wb_a1["Feed A1"].cell(3, 6).value,
        )
        self.assertNotIn(shared_a.name, wb_a1["Feed A1"].cell(3, 6).value)
        self.assertIn(
            f'Full list: {shared_a.name}, sheet "Rulebox Lists"',
            wb_a2["Ruleboxes"].cell(2, 7).value,
        )
        self.assertIn(
            f'Full list: {shared_b.name}, sheet "Rulebox Lists"',
            wb_b1["Ruleboxes"].cell(2, 7).value,
        )
        summary_ws = load_workbook(summary_path)["Ruleboxes"]
        summary_details = [
            summary_ws.cell(r, 13).value or "" for r in range(2, 6)
        ]
        self.assertIn(
            f'Full list: {shared_a.name}, sheet "Rulebox Lists"',
            summary_details[0],
        )
        self.assertIn('Full list: sheet "Rulebox Lists"', summary_details[1])
        self.assertNotIn(shared_a.name, summary_details[1])
        self.assertIn(
            f'Full list: {shared_a.name}, sheet "Rulebox Lists"',
            summary_details[2],
        )
        self.assertIn(
            f'Full list: {shared_b.name}, sheet "Rulebox Lists"',
            summary_details[3],
        )
        ws_a = load_workbook(shared_a)["Rulebox Lists"]
        # Deduped across Feed A1 and Feed A2: one block of 120 rows.
        self.assertEqual(ws_a.max_row, 1 + 120)
        self.assertEqual(ws_a.cell(2, 1).value, reporter._list_ref(raw_a))
        self.assertEqual(ws_a.cell(2, 3).value, "Intermediate")
        self.assertEqual(ws_a.cell(2, 6).value, "Shared Box")
        ws_b = load_workbook(shared_b)["Rulebox Lists"]
        self.assertEqual(ws_b.max_row, 1 + 130)
        self.assertEqual(ws_b.cell(2, 1).value, reporter._list_ref(raw_b))
        self.assertEqual(ws_b.cell(2, 4).value, "InterB")

    def test_shared_intermediate_lists_flat_layout_uses_site_prefix(
        self,
    ) -> None:
        raw_a = "\n".join(self._values(120, start=100000))
        raw_b = "\n".join(self._values(130, start=900000))
        results = [
            ChannelResult(
                selection=make_selection(
                    "501",
                    project_name="Proj",
                    site_id="100",
                    site_name="Shop",
                    channel_name="Feed A",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
                ruleboxes=[
                    _make_box(
                        stage="intermediate",
                        attribute="InterA",
                        box_id="601",
                        pid="p601",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "search", "textarea", raw_a
                            ),
                        ),
                    )
                ],
            ),
            ChannelResult(
                selection=make_selection(
                    "502",
                    project_name="Proj",
                    site_id="200",
                    site_name="Shop",
                    channel_name="Feed B",
                ),
                rows=[["Imp", "Rule", "Inter", "Main Source"]],
                has_export=False,
                ruleboxes=[
                    _make_box(
                        stage="intermediate",
                        attribute="InterB",
                        box_id="701",
                        pid="p701",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "input", "textarea", raw_b
                            ),
                        ),
                    )
                ],
            ),
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(
                results, self.tmp, workers=1, group_by_site=False
            )
        self.assertEqual(len(paths), 5)  # 2 feeds + 2 site lists + summary
        self.assertEqual(
            [p.parent for p in paths],
            [self.tmp / "Proj"] * 4 + [self.tmp],
        )
        shared = paths[2:4]
        self.assertRegex(
            shared[0].name,
            r"^Shop__Rulebox Lists__\d{8}_\d{6}\.xlsx$",
        )
        self.assertRegex(
            shared[1].name,
            r"^Shop__Rulebox Lists__200__\d{8}_\d{6}\.xlsx$",
        )
        self.assertEqual(
            load_workbook(shared[0])["Rulebox Lists"].max_row, 1 + 120
        )
        self.assertEqual(
            load_workbook(shared[1])["Rulebox Lists"].max_row, 1 + 130
        )
        for feed_path, shared_path in zip(paths[:2], shared):
            wb = load_workbook(feed_path)
            self.assertEqual(wb.sheetnames, [wb.sheetnames[0], "Ruleboxes"])
            cell = wb["Ruleboxes"].cell(2, 7).value
            self.assertIn(
                f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
                cell,
            )
        summary_ws = load_workbook(paths[4])["Ruleboxes"]
        self.assertIn(
            f'Full list: {shared[0].name}, sheet "Rulebox Lists"',
            summary_ws.cell(2, 13).value,
        )
        self.assertIn(
            f'Full list: {shared[1].name}, sheet "Rulebox Lists"',
            summary_ws.cell(3, 13).value,
        )

    def test_shared_intermediate_lists_clip_warning(self) -> None:
        raw = "x" * 40000
        result = ChannelResult(
            selection=make_selection("500", channel_name="Feed Huge"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    display_title="Huge List Box",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "input", "textarea", raw
                        ),
                    ),
                )
            ],
        )
        messages: list[str] = []
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(
                [result], self.tmp, workers=1, on_warning=messages.append
            )
        self.assertEqual(len(paths), 3)
        self.assertEqual(len(messages), 2)
        self.assertTrue(
            messages[0].startswith(
                "[WARN] Shared Rulebox Lists (Rulebox Lists__"
            )
        )
        self.assertIn("1 cell(s) truncated", messages[0])
        self.assertIn("Rulebox Lists / Inter", messages[0])
        self.assertTrue(
            messages[1].startswith(
                "[WARN] Report truncation summary: 1 cell(s) truncated"
            )
        )
        self.assertIn("the shared Rulebox Lists workbook(s)", messages[1])

    def test_short_list_params_stay_inline_without_list_sheet(self) -> None:
        # 25 values were compacted under the old 10-value threshold; with
        # the new defaults (> 100 values / > 5000 chars) they stay inline.
        short = "\n".join(self._values(25))
        result = ChannelResult(
            selection=make_selection("500", channel_name="Feed Short"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "search", "textarea", short
                        ),
                    ),
                )
            ],
        )
        paths = reporter.write_reports([result], self.tmp, workers=1)
        self.assertEqual(list(self.tmp.rglob("*_rulebox_lists")), [])
        # Feed report + summary; no shared list workbook is needed.
        self.assertEqual(len(paths), 2)
        wb = load_workbook(paths[0])
        self.assertNotIn("Rulebox Lists", wb.sheetnames)
        ws = wb[wb.sheetnames[0]]
        cell = ws.cell(3, 3)
        self.assertIn(f"search:\n{short}", cell.value)
        self.assertNotIn("Full list:", cell.value)
        self.assertNotIn("full list:", cell.value)


class RawListSheetTests(unittest.TestCase):
    """Regression tests for the streamed (raw XML) Rulebox Lists writer."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_raw_lists_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )

    def _tricky_entries(self) -> list[dict]:
        return [
            {
                "ref": "L-aaa111",
                "param": "input",
                "stage": "Intermediate",
                "attribute": "Attr & <A>",
                "order": 1,
                "rulebox": 'Box "quoted" {r} <One> & Two',
                "box_id": "601",
                "pid": "p601",
                "values": [
                    "=1+1",
                    "  leading and trailing  ",
                    'a & b < c > d "quoted" \'apos\'',
                    "tab\tinside",
                    "bad\x0bcontrol",
                    "emoji ✓ 中文",
                    "",
                ],
            },
            {
                "ref": "L-bbb222",
                "param": "search",
                "stage": "Export",
                "attribute": "AttrB",
                "order": 2,
                "rulebox": "",
                "box_id": "",
                "pid": "",
                "values": ["v1", "v2"],
            },
        ]

    def test_raw_sheet_matches_openpyxl_reference(self) -> None:
        entries = self._tricky_entries()
        ref_path = self.tmp / "reference.xlsx"
        raw_path = self.tmp / "raw.xlsx"
        ref_wb = Workbook()
        ref_ws = ref_wb.active
        ref_ws.title = "Rulebox Lists"
        ref_stats = reporter._TruncationStats()
        reporter._fill_rulebox_lists_sheet(
            ref_wb, ref_ws, entries, stats=ref_stats
        )
        ref_wb.save(ref_path)

        raw_stats = reporter._write_shared_rulebox_lists(raw_path, entries)
        self.assertEqual(raw_stats.cells, ref_stats.cells)
        self.assertEqual(raw_stats.max_omitted, ref_stats.max_omitted)
        self.assertEqual(raw_stats.worst_label, ref_stats.worst_label)

        with zipfile.ZipFile(raw_path) as archive:
            self.assertIsNone(archive.testzip())
        with zipfile.ZipFile(raw_path) as raw_zip, zipfile.ZipFile(
            ref_path
        ) as ref_zip:
            raw_sheet = raw_zip.read("xl/worksheets/sheet1.xml").decode(
                "utf-8"
            )
            ref_sheet = ref_zip.read("xl/worksheets/sheet1.xml").decode(
                "utf-8"
            )
            # The template keeps openpyxl's styles untouched.
            self.assertEqual(
                raw_zip.read("xl/styles.xml"), ref_zip.read("xl/styles.xml")
            )

        dim_re = r'<dimension ref="[^"]*"\s*/>'
        raw_prefix = raw_sheet[: raw_sheet.index("<sheetData>")]
        ref_prefix = ref_sheet[: ref_sheet.index("<sheetData>")]
        self.assertEqual(
            re.sub(dim_re, "", raw_prefix), re.sub(dim_re, "", ref_prefix)
        )
        self.assertEqual(
            raw_sheet[raw_sheet.index("</sheetData>") :],
            ref_sheet[ref_sheet.index("</sheetData>") :],
        )
        self.assertEqual(
            re.search(r'<row r="1".*?</row>', raw_sheet, re.DOTALL).group(0),
            re.search(r'<row r="1".*?</row>', ref_sheet, re.DOTALL).group(0),
        )
        total = reporter._list_sheet_total_rows(entries)
        # read_only readers depend on <dimension> covering every row.
        self.assertIn(f'<dimension ref="A1:J{total + 1}"', raw_sheet)

        raw_wb = load_workbook(raw_path)
        ref_loaded = load_workbook(ref_path)
        rws = raw_wb["Rulebox Lists"]
        fws = ref_loaded["Rulebox Lists"]
        self.assertEqual(rws.max_row, fws.max_row)
        self.assertEqual(rws.max_column, fws.max_column)
        self.assertEqual(rws.freeze_panes, fws.freeze_panes)
        self.assertEqual(rws.auto_filter.ref, fws.auto_filter.ref)
        self.assertEqual(
            [rws.column_dimensions[c].width for c in "ABCDEFGHIJ"],
            [fws.column_dimensions[c].width for c in "ABCDEFGHIJ"],
        )
        for row in range(1, fws.max_row + 1):
            for col in range(1, fws.max_column + 1):
                raw_cell = rws.cell(row, col)
                ref_cell = fws.cell(row, col)
                self.assertEqual(raw_cell.value, ref_cell.value, (row, col))
                self.assertEqual(
                    raw_cell.data_type, ref_cell.data_type, (row, col)
                )
                self.assertEqual(
                    raw_cell.style_id, ref_cell.style_id, (row, col)
                )
        # Formula-like text stays text; leading/trailing spaces and braces
        # in metadata survive the streaming path.
        self.assertEqual(rws.cell(2, 10).data_type, "s")
        self.assertEqual(rws.cell(2, 10).value, "=1+1")
        self.assertEqual(rws.cell(3, 10).value, "  leading and trailing  ")
        self.assertIn("{r}", rws.cell(2, 6).value)

        ro_wb = load_workbook(raw_path, read_only=True)
        try:
            rows = list(ro_wb["Rulebox Lists"].iter_rows(values_only=True))
        finally:
            ro_wb.close()
        self.assertEqual(len(rows), total + 1)
        self.assertEqual(rows[2][9], "  leading and trailing  ")
        self.assertEqual(rows[-1][9], "v2")

    def test_raw_feed_sheet_streams_across_flush_boundary(self) -> None:
        boundary = reporter._LIST_SHEET_FLUSH_ROWS
        total = boundary + 5
        values = [f"val-{i}" for i in range(total)]
        raw = "\n".join(values)
        result = ChannelResult(
            selection=make_selection("510", channel_name="Feed Stream"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    display_title="Stream Box",
                    params=(
                        rulebox.RuleBoxParam("", "input", "textarea", raw),
                    ),
                )
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports([result], self.tmp, workers=1)
        wb = load_workbook(paths[0])
        self.assertEqual(
            wb.sheetnames, ["Feed Stream", "Ruleboxes", "Rulebox Lists"]
        )
        ws = wb["Rulebox Lists"]
        self.assertEqual(ws.max_row, 1 + total)
        self.assertEqual(ws.max_column, 10)
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws.auto_filter.ref, f"A1:J{1 + total}")
        self.assertEqual(
            [ws.column_dimensions[c].width for c in "ABCDEFGHIJ"],
            reporter._RULEBOX_LIST_WIDTHS,
        )
        self.assertEqual(ws.cell(2, 9).value, 1)
        self.assertEqual(ws.cell(2, 10).value, "val-0")
        # Data row k lives at sheet row k + 1; these two rows straddle the
        # first buffered flush.
        self.assertEqual(ws.cell(boundary + 1, 9).value, boundary)
        self.assertEqual(
            ws.cell(boundary + 1, 10).value, f"val-{boundary - 1}"
        )
        self.assertEqual(ws.cell(boundary + 2, 9).value, boundary + 1)
        self.assertEqual(ws.cell(boundary + 2, 10).value, f"val-{boundary}")
        self.assertEqual(ws.cell(1 + total, 9).value, total)
        self.assertEqual(ws.cell(1 + total, 10).value, f"val-{total - 1}")
        self.assertEqual(
            ws.cell(1 + total, 10).style_id, ws.cell(2, 10).style_id
        )
        self.assertTrue(ws.cell(1, 1).font.bold)
        ro_wb = load_workbook(paths[0], read_only=True)
        try:
            rows = list(ro_wb["Rulebox Lists"].iter_rows(values_only=True))
        finally:
            ro_wb.close()
        self.assertEqual(len(rows), 1 + total)
        self.assertEqual(rows[-1][9], f"val-{total - 1}")

    def test_raw_feed_sheet_truncation_stats_and_warning(self) -> None:
        values = ["x" * 40000] + [f"v{i}" for i in range(100)]
        raw = "\n".join(values)
        result = ChannelResult(
            selection=make_selection("511", channel_name="Feed Huge List"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    display_title="Huge Box",
                    params=(
                        rulebox.RuleBoxParam("", "input", "textarea", raw),
                    ),
                )
            ],
        )
        messages: list[str] = []
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(
                [result], self.tmp, workers=1, on_warning=messages.append
            )
        self.assertEqual(len(paths), 2)  # feed + summary
        self.assertEqual(len(messages), 2)
        self.assertTrue(messages[0].startswith("[WARN] Report Feed Huge List"))
        self.assertIn("1 cell(s) truncated", messages[0])
        self.assertIn("Rulebox Lists / ExpAttr", messages[0])
        self.assertTrue(
            messages[1].startswith(
                "[WARN] Report truncation summary: 1 cell(s) truncated"
            )
        )
        wb = load_workbook(paths[0])
        ws = wb["Rulebox Lists"]
        self.assertEqual(ws.max_row, 1 + len(values))
        clipped = ws.cell(2, 10).value
        self.assertTrue(clipped.startswith("⚠ TRUNCATED"))
        self.assertLessEqual(len(clipped), reporter._EXCEL_CELL_MAX)

    def test_raw_writer_failure_falls_back_to_openpyxl(self) -> None:
        export_values = ["x" * 40000] + [f"e{i}" for i in range(100)]
        inter_values = [f"i{i}" for i in range(120)]
        result = ChannelResult(
            selection=make_selection(
                "512",
                project_name="Proj",
                site_name="Shop A",
                channel_name="Feed Fallback",
            ),
            rows=[["Imp", "IntTitle", "Inter", "ExpTitle", "ExpAttr", "Src"]],
            has_export=True,
            ruleboxes=[
                _make_box(
                    stage="export",
                    attribute="ExpAttr",
                    display_title="Export Box",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "input", "textarea", "\n".join(export_values)
                        ),
                    ),
                ),
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    display_title="Inter Box",
                    params=(
                        rulebox.RuleBoxParam(
                            "", "search", "textarea", "\n".join(inter_values)
                        ),
                    ),
                ),
            ],
        )
        captured = io.StringIO()
        with mock.patch.object(
            reporter,
            "_write_raw_list_sheet",
            side_effect=RuntimeError("boom"),
        ):
            with contextlib.redirect_stdout(captured):
                paths = reporter.write_reports([result], self.tmp, workers=1)
        printed = captured.getvalue()
        self.assertEqual(printed.count("falling back to openpyxl"), 2)
        self.assertIn("boom; falling back to openpyxl", printed)
        self.assertEqual(len(paths), 3)  # feed + shared list + summary
        feed_path, shared_path, _summary_path = paths

        feed_ws = load_workbook(feed_path)["Rulebox Lists"]
        self.assertEqual(feed_ws.max_row, 1 + len(export_values))
        self.assertEqual(feed_ws.auto_filter.ref, f"A1:J{1 + len(export_values)}")
        self.assertTrue(
            feed_ws.cell(2, 10).value.startswith("⚠ TRUNCATED")
        )
        self.assertEqual(feed_ws.cell(102, 10).value, "e99")

        shared_ws = load_workbook(shared_path)["Rulebox Lists"]
        self.assertEqual(shared_ws.max_row, 1 + len(inter_values))
        self.assertEqual(
            shared_ws.auto_filter.ref, f"A1:J{1 + len(inter_values)}"
        )
        self.assertEqual(shared_ws.cell(2, 10).value, "i0")
        self.assertEqual(shared_ws.cell(121, 10).value, "i119")
        # Truncation stats come from the fallback exactly once.
        self.assertIn("[WARN] Report Feed Fallback", printed)
        self.assertIn("1 cell(s) truncated", printed)
        self.assertNotIn("2 cell(s) truncated", printed)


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

    def test_truncation_warnings_highlight_and_english_summary(self) -> None:
        huge = "z" * 40000
        result = ChannelResult(
            selection=make_selection("500", channel_name="Feed X"),
            rows=[["Imp", "Rule", "Inter", "Main Source"]],
            has_export=False,
            ruleboxes=[
                _make_box(
                    stage="intermediate",
                    attribute="Inter",
                    display_title="Huge Box",
                    params=(
                        rulebox.RuleBoxParam("Value", "value", "text", huge),
                    ),
                )
            ],
        )
        messages: list[str] = []
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            paths = reporter.write_reports(
                [result], self.tmp, workers=1, on_warning=messages.append
            )
        self.assertEqual(len(paths), 2)
        self.assertEqual(len(messages), 3)
        self.assertTrue(
            messages[0].startswith(
                "[WARN] Report Feed X (500): 2 cell(s) truncated at "
                "Excel's 32,767-char limit"
            )
        )
        self.assertIn("max ", messages[0])
        self.assertIn("Intermediate / Inter", messages[0])
        self.assertIn("truncated cells are highlighted", messages[0])
        self.assertTrue(
            messages[1].startswith(
                "[WARN] Ruleboxes_summary: 1 cell(s) truncated"
            )
        )
        self.assertTrue(
            messages[2].startswith(
                "[WARN] Report truncation summary: 3 cell(s) truncated at "
                "Excel's 32,767-char limit"
            )
        )
        self.assertIn(
            "1 of 1 channel report(s) and the Ruleboxes summary",
            messages[2],
        )
        for message in messages:
            self.assertTrue(message.isascii())
            self.assertNotIn("截断", message)
            self.assertIn(message, buffer.getvalue())
        # Main-sheet detail cell is highlighted and starts with the warning.
        main_wb = load_workbook(paths[0])
        main_ws = main_wb[main_wb.sheetnames[0]]
        main_cell = main_ws.cell(3, 3)
        self.assertTrue(main_cell.value.startswith("⚠ TRUNCATED:"))
        self.assertTrue(
            str(main_cell.fill.start_color.rgb).endswith("FFF2CC")
        )
        self.assertTrue(str(main_cell.font.color.rgb).endswith("7F6000"))
        # Summary keeps the separate title column intact and highlights the
        # truncated Detailed Rulebox cell.
        summary_wb = load_workbook(paths[1])
        summary_ws = summary_wb["Ruleboxes"]
        self.assertEqual(summary_ws.cell(2, 11).value, "Huge Box")
        detail_cell = summary_ws.cell(2, 13)
        self.assertTrue(detail_cell.value.startswith("⚠ TRUNCATED:"))
        self.assertTrue(
            str(detail_cell.fill.start_color.rgb).endswith("FFF2CC")
        )
        self.assertTrue(str(detail_cell.font.color.rgb).endswith("7F6000"))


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

    def test_parallel_write_reports_same_truncation_warnings(self) -> None:
        huge = "q" * 40000
        results = [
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
                        display_title=f"Huge Box {i}",
                        box_id=str(600 + i),
                        params=(
                            rulebox.RuleBoxParam(
                                "Value", "value", "text", huge
                            ),
                        ),
                    )
                ],
            )
            for i in range(2)
        ]
        serial_msgs: list[str] = []
        parallel_msgs: list[str] = []
        with contextlib.redirect_stdout(io.StringIO()):
            reporter.write_reports(
                results,
                self._tmp("trunc_serial"),
                workers=1,
                on_warning=serial_msgs.append,
            )
            reporter.write_reports(
                results,
                self._tmp("trunc_parallel"),
                workers=2,
                on_warning=parallel_msgs.append,
            )
        self.assertEqual(serial_msgs, parallel_msgs)
        self.assertTrue(any("2 of 2 channel report(s)" in m for m in serial_msgs))
        self.assertEqual(
            sum(1 for m in serial_msgs if m.startswith("[WARN] Report Feed ")),
            2,
        )

    def test_parallel_shared_intermediate_lists(self) -> None:
        raw_a = "\n".join(f"A{i}" for i in range(120))
        raw_b = "\n".join(f"B{i}" for i in range(130))
        results = [
            ChannelResult(
                selection=make_selection(
                    "501",
                    project_name="Proj",
                    site_id="100",
                    site_name="Shop A",
                    channel_name="Feed A",
                ),
                rows=[["Imp", "R", "Inter", "Main Source"]],
                has_export=False,
                ruleboxes=[
                    _make_box(
                        attribute="InterA",
                        stage="intermediate",
                        box_id="601",
                        pid="p601",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "search", "textarea", raw_a
                            ),
                        ),
                    )
                ],
            ),
            ChannelResult(
                selection=make_selection(
                    "502",
                    project_name="Proj",
                    site_id="200",
                    site_name="Shop B",
                    channel_name="Feed B",
                ),
                rows=[["Imp", "R", "Inter", "Main Source"]],
                has_export=False,
                ruleboxes=[
                    _make_box(
                        attribute="InterB",
                        stage="intermediate",
                        box_id="701",
                        pid="p701",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "input", "textarea", raw_b
                            ),
                        ),
                    )
                ],
            ),
        ]
        out = self._tmp("shared")
        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(results, out, workers=2)
        self.assertEqual(len(paths), 5)  # 2 feeds + 2 site lists + summary
        shared = [p for p in paths if p.name.startswith("Rulebox Lists__")]
        self.assertEqual(len(shared), 2)
        by_site = {p.parent.name: p for p in shared}
        self.assertEqual(set(by_site), {"Shop A", "Shop B"})
        self.assertEqual(
            load_workbook(by_site["Shop A"])["Rulebox Lists"].max_row,
            1 + 120,
        )
        self.assertEqual(
            load_workbook(by_site["Shop B"])["Rulebox Lists"].max_row,
            1 + 130,
        )
        for feed_path in paths[:2]:
            wb = load_workbook(feed_path)
            self.assertNotIn("Rulebox Lists", wb.sheetnames)

    def _tmp(self, name: str) -> Path:
        path = Path(tempfile.mkdtemp(prefix=f"amg_parallel_{name}_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(path, ignore_errors=True))
        return path


class WriteProgressCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_write_cancel_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )

    def _results(self, count: int = 2) -> list[ChannelResult]:
        return [
            ChannelResult(
                selection=make_selection(
                    str(500 + i),
                    project_name="Proj",
                    channel_name=f"Feed {i}",
                ),
                rows=[["Imp", "R", "Inter", "Main Source"]],
                has_export=False,
            )
            for i in range(count)
        ]

    def test_serial_cancel_before_start_skips_all_feeds(self) -> None:
        results = self._results(2)
        cancel_event = threading.Event()
        cancel_event.set()
        progress: list[tuple[int, int, str, str]] = []
        paths = reporter.write_reports(
            results,
            self.tmp,
            workers=1,
            cancel_event=cancel_event,
            on_progress=lambda done, total, sel, status: progress.append(
                (done, total, sel.channel_id, status)
            ),
        )
        self.assertEqual(paths, [])
        self.assertEqual(
            progress,
            [
                (1, 2, "500", "cancelled"),
                (2, 2, "501", "cancelled"),
            ],
        )
        for result in results:
            self.assertTrue(result.cancelled)
            self.assertFalse(result.succeeded)
        self.assertEqual(list(self.tmp.rglob("*.xlsx")), [])

    def test_serial_cancel_midway_marks_remaining_cancelled(self) -> None:
        results = self._results(2)
        cancel_event = threading.Event()
        progress: list[tuple[int, int, str, str]] = []

        def on_progress(done, total, sel, status):
            progress.append((done, total, sel.channel_id, status))
            if status == "written":
                cancel_event.set()

        paths = reporter.write_reports(
            results,
            self.tmp,
            workers=1,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        self.assertEqual(len(paths), 1)
        self.assertTrue(results[0].succeeded)
        self.assertTrue(paths[0].exists())
        self.assertTrue(results[1].cancelled)
        self.assertFalse(results[1].succeeded)
        self.assertEqual(
            progress,
            [
                (1, 2, "500", "written"),
                (2, 2, "501", "cancelled"),
            ],
        )

    def test_cancelled_site_shared_lists_not_written(self) -> None:
        raw = "\n".join(str(100000 + i * 7) for i in range(120))

        def make_result(cid, site_id, site_name, channel):
            return ChannelResult(
                selection=make_selection(
                    cid,
                    project_name="Proj",
                    site_id=site_id,
                    site_name=site_name,
                    channel_name=channel,
                ),
                rows=[["Imp", "R", "Inter", "Main Source"]],
                has_export=False,
                ruleboxes=[
                    _make_box(
                        attribute="Inter",
                        stage="intermediate",
                        box_id=cid,
                        pid=f"p{cid}",
                        params=(
                            rulebox.RuleBoxParam(
                                "", "search", "textarea", raw
                            ),
                        ),
                    )
                ],
            )

        results = [
            make_result("500", "100", "Shop A", "Feed A"),
            make_result("501", "200", "Shop B", "Feed B"),
        ]
        cancel_event = threading.Event()

        def on_progress(done, total, sel, status):
            if status == "written":
                cancel_event.set()

        with contextlib.redirect_stdout(io.StringIO()):
            paths = reporter.write_reports(
                results,
                self.tmp,
                workers=1,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
        # Feed A + its shared site workbook + summary only: no Feed B and
        # no Shop B shared workbook.
        self.assertEqual(len(paths), 3)
        feed_path, shared_path, summary_path = paths
        self.assertEqual(feed_path.name.split("__")[0], "Feed A")
        self.assertEqual(shared_path.parent.name, "Shop A")
        self.assertTrue(results[1].cancelled)
        wb = load_workbook(feed_path)
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
            wb["Feed A"].cell(3, 3).value,
        )
        self.assertEqual(
            list((self.tmp / "Proj" / "Shop B").glob("*.xlsx")), []
        )
        summary_ws = load_workbook(summary_path)["Ruleboxes"]
        self.assertEqual(summary_ws.max_row, 2)
        self.assertIn(
            f'Full list: {shared_path.name}, sheet "Rulebox Lists"',
            summary_ws.cell(2, 13).value,
        )

    def test_parallel_write_reports_ordered_progress(self) -> None:
        results = self._results(3)
        progress: list[tuple[int, int, str, str]] = []
        paths = reporter.write_reports(
            results,
            self.tmp,
            workers=2,
            on_progress=lambda done, total, sel, status: progress.append(
                (done, total, sel.channel_id, status)
            ),
        )
        self.assertEqual(len(paths), 3)
        self.assertEqual(
            progress,
            [
                (1, 3, "500", "written"),
                (2, 3, "501", "written"),
                (3, 3, "502", "written"),
            ],
        )

    def test_parallel_cancel_before_start_skips_pool(self) -> None:
        results = self._results(3)
        cancel_event = threading.Event()
        cancel_event.set()
        progress: list[str] = []
        with mock.patch.object(
            reporter,
            "ProcessPoolExecutor",
            side_effect=AssertionError("pool should not start"),
        ):
            paths = reporter.write_reports(
                results,
                self.tmp,
                workers=2,
                cancel_event=cancel_event,
                on_progress=lambda done, total, sel, status: progress.append(
                    status
                ),
            )
        self.assertEqual(paths, [])
        self.assertEqual(progress, ["cancelled"] * 3)
        self.assertTrue(all(r.cancelled for r in results))

    def test_progress_callback_exception_is_ignored(self) -> None:
        results = self._results(1)

        def boom(*args):
            raise RuntimeError("callback error")

        paths = reporter.write_reports(
            results, self.tmp, workers=1, on_progress=boom
        )
        self.assertEqual(len(paths), 1)
        self.assertTrue(results[0].succeeded)


if __name__ == "__main__":
    unittest.main()
