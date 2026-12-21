from __future__ import annotations

import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from openpyxl import load_workbook

from core import reporter, rulebox, site_mapping
from core.connections import (
    PLACEHOLDER,
    STAGE_EXPORT,
    STAGE_INTERMEDIATE,
    STATUS_MAIN,
    STATUS_SUB,
    STATUS_WARNING,
    ConnectionMap,
)
from core.models import Channel, ChannelResult, Selection
from tests import make_selection


def _box(
    stage: str,
    attribute: str,
    *,
    box_id: str = "1",
    title: str = "Some Box",
    params: tuple = (),
    paused: bool = False,
    display_title: str = "Some Box",
):
    return rulebox.RuleBox(
        stage=stage,
        attribute=attribute,
        order=1,
        box_id=box_id,
        pid="p1",
        title=title,
        paused=paused,
        segments=("s",),
        schedule="Always execute",
        tags=("t",),
        groups=("g",),
        params=params,
        display_title=display_title,
        description="desc",
    )


def _result(
    channel_id: str,
    rows: list[list[str]],
    connections: ConnectionMap | None = None,
    ruleboxes: list | None = None,
    *,
    channel_name: str = "Feed",
    site_name: str = "Shop A",
    site_id: str = "100",
    project_name: str = "Proj",
    feed_url: str = "",
    error: str | None = None,
) -> ChannelResult:
    sel = make_selection(
        channel_id,
        project_id="p-" + site_id,
        project_name=project_name,
        site_id=site_id,
        site_name=site_name,
        channel_name=channel_name,
    )
    if feed_url:
        sel = Selection(
            project_id=sel.project_id,
            project_name=sel.project_name,
            site_id=sel.site_id,
            site_name=sel.site_name,
            channel_id=sel.channel_id,
            channel_name=sel.channel_name,
            dataflow_url=sel.dataflow_url,
            feed_url=feed_url,
        )
    return ChannelResult(
        selection=sel,
        rows=rows,
        has_export=True,
        connections=connections,
        ruleboxes=list(ruleboxes or []),
        error=error,
    )


class SelectionFeedUrlTests(unittest.TestCase):
    def test_channel_to_selection_carries_destination_url(self) -> None:
        channel = Channel(
            id="c1",
            name="Feed",
            site_id="s1",
            site_name="Site",
            project_id="p1",
            project_name="Proj",
            url="https://dest.example/feed.csv",
            fmt="csv",
        )
        selection = channel.to_selection("https://df.example")
        self.assertEqual(selection.feed_url, "https://dest.example/feed.csv")


class MappingChainTests(unittest.TestCase):
    def test_main_chain_keeps_export_inter_and_main_import(self) -> None:
        rows = [
            ["Imp1", "R", "Inter1", "ER", "Exp1", "Main Source"],
            ["Imp1", "R", "Inter1", "ER", "Exp1", "Main Source"],
            ["Imp2", "R", "Inter2", "ER", "Exp2", "Main Source"],
        ]
        cm = ConnectionMap(
            import_links={
                ("Imp1", "Inter1"): STATUS_MAIN,
                ("Imp2", "Inter2"): STATUS_SUB,
            },
            export_links={
                ("Inter1", "Exp1"): STATUS_MAIN,
                ("Inter2", "Exp2"): STATUS_MAIN,
            },
        )
        chains = site_mapping.build_chains(_result("1", rows, cm))
        self.assertEqual(
            [(c.export_attr, c.intermediate_attr, c.import_attr) for c in chains],
            [("Exp1", "Inter1", "Imp1"), ("Exp2", "Inter2", "NOT MAPPED")],
        )

    def test_sub_and_missing_export_intermediate_are_dropped(self) -> None:
        rows = [
            ["Imp1", "R", "Inter1", "ER", "ExpSub", "Main Source"],
            ["Imp2", "R", "Inter2", "ER", "ExpNoLink", "Main Source"],
            ["Imp3", "R", "Inter3", "ER", "", "Main Source"],
            ["Imp4", "R", "", "ER", "", "Main Source"],
            ["", "", "InterOnly", "", "", ""],
        ]
        cm = ConnectionMap(
            import_links={("Imp1", "Inter1"): STATUS_MAIN},
            export_links={("Inter1", "ExpSub"): STATUS_SUB},
        )
        self.assertEqual(
            site_mapping.build_chains(_result("1", rows, cm)), []
        )

    def test_warning_edges_and_placeholder_text_are_kept(self) -> None:
        rows = [
            ["Imp1", "R", "Inter1", "ER", "ExpWarn", "Main Source"],
            ["[Column not defined]", "R", "Inter2", "ER", "Exp2", "Main Source"],
        ]
        cm = ConnectionMap(
            import_links={
                ("Imp1", "Inter1"): STATUS_SUB,
                (PLACEHOLDER, "Inter2"): STATUS_WARNING,
            },
            export_links={
                (PLACEHOLDER, "ExpWarn"): STATUS_WARNING,
                ("Inter2", "Exp2"): STATUS_MAIN,
            },
        )
        chains = site_mapping.build_chains(_result("1", rows, cm))
        self.assertEqual(
            [(c.export_attr, c.intermediate_attr, c.import_attr) for c in chains],
            [
                ("ExpWarn", PLACEHOLDER, "NOT MAPPED"),
                ("Exp2", "Inter2", PLACEHOLDER),
            ],
        )

    def test_export_filter_matches_export_or_intermediate_not_import(self) -> None:
        rows = [
            ["Imp1", "R", "Inter1", "ER", "Exp1", "Main Source"],
            ["Imp2", "R", "Inter2", "ER", "Exp2", "Main Source"],
            ["Imp3", "R", "Inter3", "ER", "Exp3", "Main Source"],
        ]
        cm = ConnectionMap(
            import_links={
                ("Imp1", "Inter1"): STATUS_MAIN,
                ("stock_amount", "Inter2"): STATUS_MAIN,
                ("Imp3", "Inter3"): STATUS_MAIN,
            },
            export_links={
                ("Inter1", "Exp1"): STATUS_MAIN,
                ("Inter2", "Exp2"): STATUS_MAIN,
                ("Inter3", "Exp3"): STATUS_MAIN,
            },
        )
        result = _result("1", rows, cm)
        exact = site_mapping.build_chains(result, ("exp1",), "exact")
        self.assertEqual([c.export_attr for c in exact], ["Exp1"])
        broad = site_mapping.build_chains(result, ("inter2",), "broad")
        self.assertEqual([c.export_attr for c in broad], ["Exp2"])
        only_import = site_mapping.build_chains(result, ("stock",), "broad")
        self.assertEqual(only_import, [])

    def test_no_connection_map_or_export_only_rows_produce_no_chains(self) -> None:
        rows = [["Imp1", "R", "Inter1", "ER", "Exp1", "Main Source"]]
        self.assertEqual(site_mapping.build_chains(_result("1", rows)), [])
        # Import connection only: no main export edge -> no retained row.
        cm = ConnectionMap(import_links={("Imp1", "Inter1"): STATUS_MAIN})
        self.assertEqual(
            site_mapping.build_chains(_result("1", rows, cm)), []
        )

    def test_no_rules_label_limits_attrs_to_ten(self) -> None:
        attrs = [f"attr{i}" for i in range(12)]
        label = site_mapping.no_rules_label("Feed X", attrs)
        self.assertEqual(
            label,
            "Feed X - no related "
            + ", ".join(f"attr{i}" for i in range(10))
            + " rule(s)",
        )
        self.assertEqual(site_mapping.no_rules_label("Feed X", []), "Feed X")
        self.assertEqual(
            site_mapping.no_rules_label("Feed X", [" stock ", "price"]),
            "Feed X - no related stock, price rule(s)",
        )


class SiteMappingReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_site_mapping_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.long_values = "\n".join(
            f"value-{i}" for i in range(1, 120)
        )

    def _write(
        self,
        results: list[ChannelResult],
        *,
        attrs: tuple[str, ...] = (),
        match: str = "exact",
        cancel_event: threading.Event | None = None,
        on_warning=None,
        on_progress=None,
    ) -> list[Path]:
        return reporter.write_reports(
            results,
            self.tmp / "reports",
            site_rule_mapping_only=True,
            rulebox_attrs=attrs,
            rulebox_attr_match=match,
            cancel_event=cancel_event,
            on_warning=on_warning,
            on_progress=on_progress,
        )

    def test_workbook_layout_rows_merges_rules_and_lists(self) -> None:
        rows1 = [
            ["Imp1", "R1", "Inter1", "ER1", "Exp1", "Main Source"],
            ["Imp2", "R2", "Inter2", "ER2", "Exp2", "Main Source"],
            ["Imp3", "R3", "Inter3", "ER3", "Exp3", "Main Source"],
        ]
        cm1 = ConnectionMap(
            import_links={
                ("Imp1", "Inter1"): STATUS_MAIN,
                ("Imp2", "Inter2"): STATUS_SUB,
            },
            export_links={
                ("Inter1", "Exp1"): STATUS_MAIN,
                ("Inter2", "Exp2"): STATUS_MAIN,
                ("Inter3", "Exp3"): STATUS_SUB,
            },
        )
        box_exp = _box(
            STAGE_EXPORT,
            "Exp1",
            box_id="b1",
            params=(
                rulebox.RuleBoxParam(
                    "Mode", "mode", "select", "Text After", ()
                ),
            ),
        )
        box_inter = _box(
            STAGE_INTERMEDIATE,
            "Inter1",
            box_id="b2",
            title="inter_box",
            paused=True,
            params=(
                rulebox.RuleBoxParam(
                    "Search", "search", "textarea", self.long_values, ()
                ),
            ),
        )
        res1 = _result(
            "1",
            rows1,
            cm1,
            [box_exp, box_inter],
            channel_name="Feed One",
            feed_url="https://shop.example/feed1.csv",
        )
        # Second channel shares the same long list -> one List Ref column.
        rows2 = [["Imp9", "R", "Inter9", "ER", "Exp9", "Main Source"]]
        cm2 = ConnectionMap(
            import_links={("Imp9", "Inter9"): STATUS_MAIN},
            export_links={("Inter9", "Exp9"): STATUS_MAIN},
        )
        box_shared = _box(
            STAGE_INTERMEDIATE,
            "Inter9",
            box_id="b9",
            params=(
                rulebox.RuleBoxParam(
                    "Search", "search", "textarea", self.long_values, ()
                ),
            ),
        )
        res2 = _result(
            "2", rows2, cm2, [box_shared], channel_name="Feed Two"
        )
        # Feed with no retained chain.
        rows3 = [["Imp8", "R", "Inter8", "ER", "Exp8", "Main Source"]]
        cm3 = ConnectionMap(
            import_links={("Imp8", "Inter8"): STATUS_MAIN},
            export_links={("Inter8", "Exp8"): STATUS_SUB},
        )
        res3 = _result("3", rows3, cm3, channel_name="Feed None")
        failed = _result("4", [], channel_name="Feed Fail", error="ERROR: boom")

        warnings: list[str] = []
        progress: list[tuple] = []
        paths = self._write(
            [res1, res2, res3, failed],
            attrs=(),
            on_warning=warnings.append,
            on_progress=lambda *args: progress.append(args),
        )

        self.assertEqual(len(paths), 1)
        path = paths[0]
        self.assertEqual(path.parent, self.tmp / "reports" / "Proj" / "Shop A")
        self.assertTrue(path.name.startswith("Shop A_ruleboxes_"))
        self.assertTrue(path.name.endswith(".xlsx"))
        self.assertEqual(warnings, [])
        self.assertEqual(
            [p[3] for p in progress], ["written", "written", "written"]
        )
        errors_path = self.tmp / "reports" / reporter.ERRORS_FILENAME
        self.assertTrue(errors_path.exists())
        err_wb = load_workbook(errors_path)
        self.assertEqual(err_wb["Errors"].cell(2, 4).value, "4")
        # No per-channel reports or summary workbook in this mode.
        xlsx_files = sorted(
            p.name for p in (self.tmp / "reports").rglob("*.xlsx")
        )
        self.assertEqual(
            xlsx_files, sorted([path.name, reporter.ERRORS_FILENAME])
        )

        wb = load_workbook(path)
        self.assertEqual(wb.sheetnames, ["Shop A", "Rulebox Lists"])
        ws = wb["Shop A"]
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws.max_column, 7)
        self.assertEqual(ws.auto_filter.ref, "A1:G5")
        headers = [ws.cell(1, c).value for c in range(1, 8)]
        self.assertEqual(
            headers,
            [
                "feed name",
                "link",
                "Export attribute",
                "rules",
                "Intermediate attribute",
                "rules",
                "Import attribute",
            ],
        )
        # Header fills: attrs orange, rules green, first two unfilled.
        self.assertIsNone(ws.cell(1, 1).fill.fill_type)
        self.assertIsNone(ws.cell(1, 2).fill.fill_type)
        for col in (3, 5, 7):
            self.assertEqual(ws.cell(1, col).fill.fill_type, "solid")
            self.assertEqual(
                ws.cell(1, col).fill.start_color.rgb[-6:], "FBE3D6"
            )
            self.assertEqual(ws.cell(1, col).font.name, "Segoe UI")
            self.assertEqual(ws.cell(1, col).font.color.rgb, "FF2F4255")
        for col in (4, 6):
            self.assertEqual(ws.cell(1, col).fill.fill_type, "solid")
            self.assertEqual(
                ws.cell(1, col).fill.start_color.rgb[-6:], "C2F1C8"
            )

        # Rows 2-3 belong to Feed One (merged A); row 4 Feed Two; row 5 no rule.
        self.assertEqual(
            [str(r) for r in ws.merged_cells.ranges], ["A2:A3"]
        )
        self.assertEqual(ws.cell(2, 1).value, "Feed One")
        self.assertIsNone(ws.cell(3, 1).value)
        self.assertEqual(ws.cell(2, 2).value, "https://shop.example/feed1.csv")
        self.assertEqual(ws.cell(3, 2).value, "https://shop.example/feed1.csv")
        self.assertEqual(ws.cell(2, 3).value, "Exp1")
        self.assertEqual(ws.cell(2, 5).value, "Inter1")
        self.assertEqual(ws.cell(2, 7).value, "Imp1")
        self.assertIn("Some Box", ws.cell(2, 4).value)
        self.assertIn("Mode: Text After", ws.cell(2, 4).value)
        inter_rule = ws.cell(2, 6).value
        self.assertIn("Some Box(🚫Paused)", inter_rule)
        self.assertIn("List Ref: L-", inter_rule)
        self.assertIn(
            'Full list: sheet "Rulebox Lists", column "List Ref L-', inter_rule
        )
        # Row 3: no main import -> NOT MAPPED; missing rules -> "/".
        self.assertEqual(ws.cell(3, 3).value, "Exp2")
        self.assertEqual(ws.cell(3, 4).value, "/")
        self.assertEqual(ws.cell(3, 5).value, "Inter2")
        self.assertEqual(ws.cell(3, 6).value, "/")
        self.assertEqual(ws.cell(3, 7).value, "NOT MAPPED")
        # Row 4: shared list also points at the same single column.
        self.assertIn(
            'Full list: sheet "Rulebox Lists", column "List Ref L-',
            ws.cell(4, 6).value,
        )
        # Row 5: unlinked feed -> red bold A only, B-G empty.
        self.assertEqual(ws.cell(5, 1).value, "Feed None")
        self.assertTrue(ws.cell(5, 1).font.b)
        self.assertEqual(ws.cell(5, 1).font.color.rgb, "FFFF0000")
        for col in range(2, 8):
            self.assertIsNone(ws.cell(5, col).value)
        # Heights are persisted by the write-only writer: header from the
        # reference styling, content-based height for rule rows, min for
        # the compact no-rule row.
        self.assertEqual(
            ws.row_dimensions[1].height, site_mapping._HEADER_ROW_HEIGHT
        )
        self.assertGreater(
            ws.row_dimensions[2].height, site_mapping._MIN_ROW_HEIGHT
        )
        self.assertEqual(
            ws.row_dimensions[5].height, site_mapping._MIN_ROW_HEIGHT
        )
        # Data styling: attributes bold, rules centered + wrapped, no borders.
        self.assertTrue(ws.cell(2, 3).font.b)
        self.assertTrue(ws.cell(2, 5).font.b)
        self.assertTrue(ws.cell(2, 7).font.b)
        self.assertFalse(ws.cell(2, 4).font.b)
        self.assertEqual(ws.cell(2, 4).alignment.horizontal, "center")
        self.assertTrue(ws.cell(2, 4).alignment.wrap_text)
        self.assertIsNone(ws.cell(2, 4).border.left.style)

        # Wide list sheet: one column per unique ref across both feeds.
        lws = wb["Rulebox Lists"]
        header = lws.cell(1, 1).value
        self.assertTrue(header.startswith("List Ref L-"))
        self.assertEqual(lws.max_column, 1)
        self.assertEqual(lws.max_row, 120)
        self.assertEqual(lws.cell(2, 1).value, "value-1")
        self.assertEqual(lws.cell(120, 1).value, "value-119")
        self.assertEqual(lws.freeze_panes, "A2")
        self.assertEqual(lws.auto_filter.ref, "A1:A120")

    def test_no_rules_feed_uses_filter_suffix_and_red_font(self) -> None:
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_SUB},
        )
        rows = [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]]
        result = _result("1", rows, cm, channel_name="Empty Feed")
        paths = self._write(
            [result], attrs=("stock", "price", "qty"), match="exact"
        )
        ws = load_workbook(paths[0])["Shop A"]
        self.assertEqual(
            ws.cell(2, 1).value,
            "Empty Feed - no related stock, price, qty rule(s)",
        )
        self.assertEqual(ws.cell(2, 1).font.color.rgb, "FFFF0000")
        for col in range(2, 8):
            self.assertIsNone(ws.cell(2, col).value)

    def test_rules_are_slashes_when_rulebox_details_absent(self) -> None:
        rows = [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]]
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_MAIN},
        )
        result = _result("1", rows, cm)
        paths = self._write([result])
        wb = load_workbook(paths[0])
        self.assertEqual(wb.sheetnames, ["Shop A"])
        ws = wb["Shop A"]
        self.assertEqual(
            [ws.cell(2, col).value for col in range(1, 8)],
            ["Feed", None, "Exp", "/", "Inter", "/", "Imp"],
        )

    def test_db_list_name_is_rendered_in_mapping_report(self) -> None:
        rows = [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]]
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_MAIN},
        )
        box = _box(
            STAGE_EXPORT,
            "Exp",
            params=(
                rulebox.RuleBoxParam(
                    "Negative Blacklist",
                    "list",
                    "select",
                    "Own_Factory_SKU",
                    (),
                    db_list="blacklist",
                ),
            ),
        )
        result = _result("1", rows, cm, [box])
        paths = self._write([result])
        ws = load_workbook(paths[0])["Shop A"]
        self.assertEqual(ws.cell(2, 4).value, "Some Box\nNegative Blacklist: Own_Factory_SKU")

    def test_long_list_cell_is_clipped_and_warns(self) -> None:
        huge = "x" * 33_000
        rows = [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]]
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_MAIN},
        )
        box = _box(
            STAGE_INTERMEDIATE,
            "Inter",
            params=(
                rulebox.RuleBoxParam("Search", "search", "textarea", huge, ()),
            ),
        )
        result = _result("1", rows, cm, [box])
        warnings: list[str] = []
        paths = self._write([result], on_warning=warnings.append)
        wb = load_workbook(paths[0])
        lws = wb["Rulebox Lists"]
        value = lws.cell(2, 1).value
        self.assertLessEqual(len(value), reporter._EXCEL_CELL_MAX)
        self.assertTrue(value.startswith("⚠ TRUNCATED"))
        self.assertTrue(any("truncated" in msg for msg in warnings))

    def test_formula_like_text_is_written_as_text(self) -> None:
        rows = [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]]
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_MAIN},
        )
        export_box = _box(
            STAGE_EXPORT,
            "Exp",
            box_id="e1",
            title="=1+1",
            display_title="=1+1",
            params=(
                rulebox.RuleBoxParam(
                    "Mode", "mode", "select", "Text After", ()
                ),
            ),
        )
        list_text = "\n".join(
            ["=SUM(A1)"] + [f"value-{i}" for i in range(1, 120)]
        )
        inter_box = _box(
            STAGE_INTERMEDIATE,
            "Inter",
            box_id="i1",
            params=(
                rulebox.RuleBoxParam(
                    "Search", "search", "textarea", list_text, ()
                ),
            ),
        )
        result = _result("1", rows, cm, [export_box, inter_box])
        paths = self._write([result])
        wb = load_workbook(paths[0])
        ws = wb["Shop A"]
        export_cell = ws.cell(2, 4)
        self.assertTrue(str(export_cell.value).startswith("=1+1"))
        self.assertEqual(export_cell.data_type, "s")
        list_cell = wb["Rulebox Lists"].cell(2, 1)
        self.assertEqual(list_cell.value, "=SUM(A1)")
        self.assertEqual(list_cell.data_type, "s")

    def test_cancelled_run_marks_results_and_writes_nothing(self) -> None:
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_MAIN},
        )
        result = _result(
            "1",
            [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]],
            cm,
        )
        cancel_event = threading.Event()
        cancel_event.set()
        statuses: list[str] = []
        paths = self._write(
            [result],
            cancel_event=cancel_event,
            on_progress=lambda *args: statuses.append(args[3]),
        )
        self.assertEqual(paths, [])
        self.assertTrue(result.cancelled)
        self.assertEqual(statuses, ["cancelled"])

    def test_duplicate_site_names_get_unique_folders(self) -> None:
        cm = ConnectionMap(
            import_links={("Imp", "Inter"): STATUS_MAIN},
            export_links={("Inter", "Exp"): STATUS_MAIN},
        )
        rows = [["Imp", "R", "Inter", "ER", "Exp", "Main Source"]]
        r1 = _result("1", rows, cm, site_name="Shop", site_id="100")
        r2 = _result("2", rows, cm, site_name="Shop", site_id="200")
        paths = self._write([r1, r2])
        self.assertEqual(
            [p.parent.name for p in paths], ["Shop", "Shop__200"]
        )


class ListSheetPlanTests(unittest.TestCase):
    def test_splits_columns_and_sheets_by_limits(self) -> None:
        ref_values = {
            "L-a": ["1", "2", "3", "4", "5"],
            "L-b": ["x", "y"],
        }
        plans, ref_sheet = site_mapping._plan_list_sheets(
            ref_values,
            "Rulebox Lists",
            used_titles={"site"},
            max_columns=2,
            max_data_rows=3,
        )
        self.assertEqual([p.title for p in plans], ["Rulebox Lists", "Rulebox Lists (2)"])
        self.assertEqual(
            [c.header for c in plans[0].columns],
            ["List Ref L-a", "List Ref L-a (2)"],
        )
        self.assertEqual(plans[0].columns[0].values, ["1", "2", "3"])
        self.assertEqual(plans[0].columns[1].values, ["4", "5"])
        self.assertEqual(
            [c.header for c in plans[1].columns], ["List Ref L-b"]
        )
        self.assertEqual(
            ref_sheet, {"L-a": "Rulebox Lists", "L-b": "Rulebox Lists (2)"}
        )

    def test_title_collision_uses_next_suffix(self) -> None:
        plans, ref_sheet = site_mapping._plan_list_sheets(
            {"L-a": ["1"]},
            "Rulebox Lists",
            used_titles={"rulebox lists"},
            max_columns=1,
            max_data_rows=10,
        )
        self.assertEqual(plans[0].title, "Rulebox Lists (2)")
        self.assertEqual(ref_sheet, {"L-a": "Rulebox Lists (2)"})


if __name__ == "__main__":
    unittest.main()
