from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from core import reporter, rulebox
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
            [ws.cell(2, c).value for c in range(1, 5)], reporter.HEADER_4
        )
        self.assertIsNone(ws.cell(2, 5).value)
        self.assertIn("500", ws.cell(1, 1).value)
        self.assertIn("A1:D1", [str(r) for r in ws.merged_cells.ranges])
        self.assertEqual(ws.cell(3, 1).value, "Imp")
        self.assertIsNone(ws.cell(4, 1).value)  # blank values become empty cells
        # Twig row is highlighted.
        self.assertEqual(ws.cell(4, 1).fill.fill_type, "solid")
        # Orphan intermediate cell is highlighted (import missing).
        self.assertEqual(ws.cell(4, 3).fill.fill_type, "solid")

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
            [ws.cell(2, c).value for c in range(1, 7)], reporter.HEADER_6
        )
        self.assertIn("A1:F1", [str(r) for r in ws.merged_cells.ranges])
        self.assertEqual(ws.cell(3, 6).value, "Src")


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
        self.assertEqual(
            [ws.cell(1, c).value for c in range(1, 15)], reporter.RULEBOX_HEADERS
        )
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
                "Mode: Text After",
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
        cell = reloaded["Ruleboxes"].cell(2, 5)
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
        self.assertEqual(paths[0].parent, self.tmp / "My Project")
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
        wb = load_workbook(paths[0])
        self.assertIn("Ruleboxes", wb.sheetnames)


if __name__ == "__main__":
    unittest.main()
