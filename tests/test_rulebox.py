from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from core import focus, rulebox, rulebox_lists
from core.models import ChannelResult, PipelineOptions
from tests import make_selection


def make_box(
    box_id: str = "501",
    *,
    title_key: str = "Append Column",
    data_title: str = "append_col",
    tooltip: str = "Appends value",
    form_html: str = "",
    schedule_html: str = "",
    segments_html: str = "",
    extra_class: str = "",
    data_pid: str = "p1",
    tags: str = "t1,t2",
    groups: str = "g1",
    extra_body_html: str = "",
) -> str:
    classes = "box" + (f" {extra_class}" if extra_class else "")
    tip = f'<i data-original-title="{tooltip}"></i>' if tooltip else ""
    return (
        f'<li box="{box_id}" class="{classes}" data-pid="{data_pid}"'
        f' data-title="{data_title}" tags="{tags}" groups="{groups}">'
        '<div class="title-bar">'
        f'<span class="title"><span data-i18n-key="{title_key}"></span>{tip}</span>'
        "</div>"
        f'<div class="form">{form_html}</div>'
        f"{segments_html}{schedule_html}{extra_body_html}"
        "</li>"
    )


def make_ul(ul_id: str, boxes: list[str]) -> str:
    return f'<ul id="{ul_id}">' + "".join(boxes) + "</ul>"


def column_title(name: str, key: str = "Export Column") -> str:
    return (
        '<li class="dataflow-column-title">'
        f'<label data-i18n-key="{key}"></label>{name}</li>'
    )


def focus_page(*parts: str) -> str:
    return "<html><body>" + "".join(parts) + "</body></html>"


class TooltipAndDescriptionTests(unittest.TestCase):
    def test_clean_tooltip_preserves_escaped_angle_brackets(self) -> None:
        raw = "Removes &lt;br&gt; and <strong>bold</strong>"
        self.assertEqual(rulebox._clean_tooltip(raw), "Removes <br> and bold")
        self.assertIn(
            "< br />",
            rulebox._clean_tooltip("line break &lt; br /&gt; with newline"),
        )
        self.assertIn(
            "< h3 >",
            rulebox._clean_tooltip("heading &lt; h3 &gt; text"),
        )

    def test_description_uses_raw_title_bar_tooltip(self) -> None:
        html = focus_page(
            make_ul(
                "dataflow-ul-output",
                [
                    make_box(
                        tooltip=(
                            "Removes &lt;br&gt; and <strong>bold</strong>"
                        )
                    )
                ],
            ),
            column_title("ExpAttr"),
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0].description, "Removes <br> and bold")
        self.assertEqual(boxes[0].display_title, "Append Column")

    def test_description_ignores_icon_tooltip_outside_title_bar(self) -> None:
        html = focus_page(
            make_ul(
                "dataflow-ul-output",
                [
                    make_box(
                        tooltip="",
                        extra_body_html=(
                            '<i class="icon" data-original-title="ICON TIP"></i>'
                        ),
                    )
                ],
            ),
            column_title("ExpAttr"),
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(boxes[0].description, "")

    def test_description_falls_back_to_help_text_key(self) -> None:
        html = focus_page(
            make_ul(
                "dataflow-ul-output",
                [
                    make_box(
                        tooltip="",
                        extra_body_html=(
                            '<div class="help-text"'
                            ' data-i18n-key="Help &amp; fallback"></div>'
                        ),
                    )
                ],
            ),
            column_title("ExpAttr"),
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(boxes[0].description, "Help & fallback")


class GoldenFocusFixtureTests(unittest.TestCase):
    """Regression coverage against a representative, desensitized page."""

    def test_golden_fixture_parse(self) -> None:
        fixture = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "rulebox_focus_golden.html"
        )
        html = fixture.read_text(encoding="utf-8")
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(
            [(b.box_id, b.stage, b.attribute, b.order) for b in boxes],
            [
                ("301", "intermediate", "Intermediate & Attr", 1),
                ("201", "export", "Exported & Attr", 1),
                ("202", "export", "Exported & Attr", 2),
            ],
        )
        # Nested option <ul><li> buttons and <template> defaults are ignored.
        self.assertNotIn("999", [b.box_id for b in boxes])
        self.assertNotIn("9999", [b.box_id for b in boxes])
        self.assertNotIn("8888", [b.box_id for b in boxes])

        first = boxes[0]
        self.assertEqual(first.display_title, "Set Value if Contains")
        self.assertEqual(first.description, "Sets a value when text matches")
        self.assertEqual(first.tags, ("assign", "replace"))
        self.assertEqual(first.groups, ("groupA", "groupB"))
        self.assertEqual(first.segments, ())
        self.assertEqual(first.schedule, "Always execute")

        export_one = boxes[1]
        self.assertEqual(export_one.display_title, "Append Column")
        self.assertEqual(export_one.description, "Append <br> and bold")
        self.assertEqual(export_one.segments, ("Wholesale", "Retail"))
        self.assertEqual(
            export_one.schedule,
            "Execute on specific days"
            " [timezone: Europe/Amsterdam; dates: 2026-01-01]",
        )
        params = {p.name: p for p in export_one.params}
        self.assertEqual(set(params), {"mode", "flag", "template", "value"})
        self.assertEqual(params["mode"].label, "Mode")
        self.assertEqual(params["mode"].value, "Text After")
        self.assertEqual(params["mode"].options, ("First", "Text After"))
        self.assertEqual(params["flag"].kind, "checkbox")
        self.assertEqual(params["flag"].value, "true")
        self.assertEqual(params["template"].kind, "textarea")
        self.assertEqual(params["template"].value, "<span>{{ value }}</span>")
        self.assertEqual(params["value"].value, "=SUM(1)")

        export_two = boxes[2]
        self.assertTrue(export_two.paused)
        self.assertEqual(export_two.description, "Fallback & help")
        self.assertEqual(
            export_two.schedule,
            "Execute between two dates"
            " [timezone: UTC; start: 2026-01-01; end: 2026-02-01;"
            " weekdays: Mon]",
        )
        self.assertEqual(export_two.params[0].value, "Keep")

    def test_strip_template_blocks_handles_nesting(self) -> None:
        html = (
            "before<template id='a'>A<template id='b'>B</template>C</template>"
            "after"
        )
        self.assertEqual(rulebox._strip_template_blocks(html), "beforeafter")

    def test_tree_builder_keeps_only_rulebox_regions(self) -> None:
        html = focus_page(
            '<div class="chrome"><p>noise</p>'
            '<ul id="other"><li box="9" class="box"></li></ul></div>',
            '<section class="wrapper">',
            make_ul("dataflow-ul-output", [make_box("1")]),
            "</section>",
            '<div class="noise"><span>ignore me</span></div>',
            column_title("Exp"),
        )
        root = rulebox._parse_document(html)
        self.assertEqual(
            [(node.tag, node.attrs.get("id")) for node in root.children],
            [("ul", "dataflow-ul-output"), ("li", None)],
        )
        self.assertEqual(
            root.children[1].attrs.get("class"),
            "dataflow-column-title",
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(
            [(box.box_id, box.attribute) for box in boxes],
            [("1", "Exp")],
        )

    def test_textarea_template_markup_is_preserved(self) -> None:
        template_value = '<template id="x">inner</template>'
        html = focus_page(
            make_ul(
                "dataflow-ul-output",
                [
                    make_box(
                        "1",
                        form_html=(
                            '<textarea name="template">'
                            f"{template_value}</textarea>"
                        ),
                    )
                ],
            ),
            column_title("Exp"),
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(len(boxes), 1)
        params = {p.name: p.value for p in boxes[0].params}
        self.assertEqual(params["template"], template_value)

    def test_diagnose_reports_missing_structures(self) -> None:
        self.assertEqual(
            rulebox.diagnose_focus_page(
                "<html><body><p>nothing</p></body></html>"
            ),
            [
                "no rulebox list containers"
                " (#dataflow-ul-input / #dataflow-ul-output)",
                "no column titles (.dataflow-column-title)",
            ],
        )
        no_cards = (
            '<li class="dataflow-column-title">Exp</li>'
            '<ul id="dataflow-ul-output"><li>not a box</li></ul>'
        )
        self.assertEqual(
            rulebox.diagnose_focus_page(no_cards),
            ["rulebox list present but no .box cards found"],
        )
        no_titles = (
            '<ul id="dataflow-ul-output">'
            '<li box="1" class="box"></li></ul>'
        )
        self.assertEqual(
            rulebox.diagnose_focus_page(no_titles),
            ["no column titles (.dataflow-column-title)"],
        )


class RuleBoxParsingTests(unittest.TestCase):
    def test_parse_box_metadata_and_params(self) -> None:
        form = (
            "<table><tr><td>Mode:</td><td>"
            '<select name="mode" set="1">'
            '<option value="0">First</option>'
            '<option value="1">Text After</option>'
            "</select>"
            '<input type="checkbox" name="flag" checked>'
            '<textarea name="template"'
            ' placeholder="<look for>:<assign value>">{{ old }}</textarea>'
            '<input type="text" name="after" value="ok">'
            "</td></tr></table>"
        )
        schedule = (
            '<div class="box-scheduling-container">'
            '<input class="box-scheduling" type="radio"'
            ' value="always_execute" checked="checked">'
            "</div>"
        )
        segments = (
            '<div class="segments-container">'
            '<span class="segment" data-segment-id="2">segment text</span>'
            "</div>"
        )
        box = make_box(
            box_id="777",
            title_key="Replace Value",
            data_title="replace_value",
            tooltip="Replaces &lt;br&gt; &amp; <strong>bold</strong>",
            form_html=form,
            schedule_html=schedule,
            segments_html=segments,
            extra_class="paused",
            data_pid="pid-9",
            tags="t1, t2",
            groups="g1",
        )
        boxes = rulebox.parse_focus_page(
            focus_page(make_ul("dataflow-ul-output", [box]), column_title("ExpAttr"))
        )
        self.assertEqual(len(boxes), 1)
        parsed = boxes[0]
        self.assertEqual(parsed.stage, focus.STAGE_EXPORT)
        self.assertEqual(parsed.attribute, "ExpAttr")
        self.assertEqual(parsed.order, 1)
        self.assertEqual(parsed.box_id, "777")
        self.assertEqual(parsed.pid, "pid-9")
        self.assertEqual(parsed.title, "replace_value")
        self.assertEqual(parsed.display_title, "Replace Value")
        self.assertEqual(parsed.description, "Replaces <br> & bold")
        self.assertTrue(parsed.paused)
        self.assertEqual(parsed.segments, ("segment text",))
        self.assertEqual(parsed.schedule, "Always execute")
        self.assertEqual(parsed.tags, ("t1", "t2"))
        self.assertEqual(parsed.groups, ("g1",))

        params = {p.name: p for p in parsed.params}
        self.assertEqual(set(params), {"mode", "flag", "template", "after"})
        self.assertEqual(params["mode"].label, "Mode")
        self.assertEqual(params["mode"].kind, "select")
        self.assertEqual(params["mode"].value, "Text After")
        self.assertEqual(params["mode"].options, ("First", "Text After"))
        self.assertEqual(params["flag"].kind, "checkbox")
        self.assertEqual(params["flag"].value, "true")
        self.assertEqual(params["template"].kind, "textarea")
        self.assertEqual(params["template"].value, "{{ old }}")
        self.assertEqual(params["after"].value, "ok")

    def test_repeated_uls_map_to_following_column_titles(self) -> None:
        html = focus_page(
            make_ul("dataflow-ul-output", [make_box("1")]),
            column_title("ExpA"),
            make_ul(
                "dataflow-ul-output",
                [make_box("2"), make_box("3")],
            ),
            column_title("ExpB"),
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(
            [(b.box_id, b.attribute, b.order) for b in boxes],
            [("1", "ExpA", 1), ("2", "ExpB", 1), ("3", "ExpB", 2)],
        )
        self.assertEqual(
            [b.box_id for b in rulebox._boxes_for_target(boxes, "export", "ExpA")],
            ["1"],
        )
        self.assertEqual(
            [b.box_id for b in rulebox._boxes_for_target(boxes, "export", "ExpB")],
            ["2", "3"],
        )

    def test_input_ul_is_intermediate_stage(self) -> None:
        html = focus_page(
            make_ul("dataflow-ul-input", [make_box("4")]),
            column_title("InterX", "Intermediate Column"),
        )
        boxes = rulebox.parse_focus_page(html)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0].stage, focus.STAGE_INTERMEDIATE)
        self.assertEqual(boxes[0].attribute, "InterX")

    def test_fallback_attribute_only_matches_fallback_stage(self) -> None:
        html = focus_page(make_ul("dataflow-ul-output", [make_box("1")]))
        boxes = rulebox.parse_focus_page(
            html, fallback_stage="export", fallback_attr="Fallback"
        )
        self.assertEqual(boxes[0].attribute, "Fallback")
        boxes_other = rulebox.parse_focus_page(
            html, fallback_stage="intermediate", fallback_attr="Fallback"
        )
        self.assertEqual(boxes_other[0].attribute, "")

    def test_schedule_define_dates_and_range(self) -> None:
        dates = (
            '<div class="box-scheduling-container">'
            '<input class="box-scheduling" type="radio"'
            ' value="define_dates" checked="checked">'
            "<i>Europe/Amsterdam</i>"
            '<div class="box-scheduling-dates">'
            '<input value="2026-01-01">'
            "</div></div>"
        )
        html = focus_page(
            make_ul("dataflow-ul-output", [make_box("1", schedule_html=dates)]),
            column_title("ExpAttr"),
        )
        self.assertEqual(
            rulebox.parse_focus_page(html)[0].schedule,
            "Execute on specific days"
            " [timezone: Europe/Amsterdam; dates: 2026-01-01]",
        )

        range_html = (
            '<div class="box-scheduling-container">'
            '<input class="box-scheduling" type="radio"'
            ' value="define_range" checked="checked">'
            "<i>UTC</i>"
            '<input name="box-scheduling-range-start" value="2026-01-01">'
            '<input name="box-scheduling-range-end" value="2026-02-01">'
            '<button data-weekday="mon" class="active">Mon</button>'
            '<button data-weekday="tue">Tue</button>'
            "</div>"
        )
        html = focus_page(
            make_ul("dataflow-ul-output", [make_box("1", schedule_html=range_html)]),
            column_title("ExpAttr"),
        )
        self.assertEqual(
            rulebox.parse_focus_page(html)[0].schedule,
            "Execute between two dates"
            " [timezone: UTC; start: 2026-01-01; end: 2026-02-01;"
            " weekdays: Mon]",
        )


class RuleBoxTargetTests(unittest.TestCase):
    def test_collect_targets_4_column_has_only_intermediate(self) -> None:
        rows = [["Imp", "Text Template {{ Imp }}", "Inter", "Main Source"]]
        targets = rulebox.collect_targets(
            rows, "", (focus.STAGE_EXPORT, focus.STAGE_INTERMEDIATE)
        )
        self.assertEqual(
            [(t.stage, t.attr, t.url_id) for t in targets],
            [("intermediate", "Inter", "Inter")],
        )

    def test_collect_targets_export_filter_and_skips(self) -> None:
        html = (
            '<a href="/index/slimedit/site/100/channel/500/ef/c%3A12/focus/export"'
            ' title="Exp &amp; Attr">x</a>'
        )
        rows = [
            ["Imp", "", "Pan", "Rule", "Exp & Attr", "Src"],
            ["Imp2", "Rule2", rulebox.PLACEHOLDER, "Rule", "Exp & Attr", "Src"],
            ["Imp3", "Rule3", "Inter", "Rule2", "Exp & Attr", "Src"],
            ["Imp4", "Rule4", "Inter2", "Rule3", "Other", "Src"],
        ]
        targets = rulebox.collect_targets(rows, html, (focus.STAGE_EXPORT,))
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].stage, focus.STAGE_EXPORT)
        self.assertEqual(targets[0].attr, "Exp & Attr")
        self.assertEqual(targets[0].url_id, "c%3A12")

        filtered = rulebox.collect_targets(
            rows, html, (focus.STAGE_EXPORT,), attrs=("exp & attr",)
        )
        self.assertEqual(len(filtered), 1)
        filtered_out = rulebox.collect_targets(
            rows, html, (focus.STAGE_EXPORT,), attrs=("Other",)
        )
        self.assertEqual(filtered_out, [])

    def test_collect_targets_broad_matches_substring(self) -> None:
        html = (
            '<a href="/index/slimedit/site/100/channel/500/ef/c%3A12/focus/export"'
            ' title="Exp &amp; Attr">x</a>'
        )
        rows = [["Imp", "Rule", "Inter", "RuleX", "Exp & Attr", "Src"]]
        broad = rulebox.collect_targets(
            rows,
            html,
            (focus.STAGE_EXPORT,),
            attrs=("attr",),
            match=rulebox.ATTR_MATCH_BROAD,
        )
        self.assertEqual(
            [(t.stage, t.attr) for t in broad], [("export", "Exp & Attr")]
        )
        exact = rulebox.collect_targets(
            rows,
            html,
            (focus.STAGE_EXPORT,),
            attrs=("attr",),
            match=rulebox.ATTR_MATCH_EXACT,
        )
        self.assertEqual(exact, [])
        none_broad = rulebox.collect_targets(
            rows,
            html,
            (focus.STAGE_EXPORT,),
            attrs=("missing",),
            match=rulebox.ATTR_MATCH_BROAD,
        )
        self.assertEqual(none_broad, [])

    def test_collect_targets_broad_matches_intermediate_and_any_token(self) -> None:
        rows = [["Imp", "Rule", "Inter", "RuleX", "ExpAttr", "Src"]]
        targets = rulebox.collect_targets(
            rows,
            "",
            (focus.STAGE_INTERMEDIATE,),
            attrs=("nope", "inter"),
            match=rulebox.ATTR_MATCH_BROAD,
        )
        self.assertEqual(
            [(t.stage, t.attr) for t in targets],
            [("intermediate", "Inter")],
        )
        exact = rulebox.collect_targets(
            rows,
            "",
            (focus.STAGE_INTERMEDIATE,),
            attrs=("int",),
            match=rulebox.ATTR_MATCH_EXACT,
        )
        self.assertEqual(exact, [])

    def test_collect_targets_reports_missing_field_id(self) -> None:
        rows = [["Imp", "Rule", "Inter", "RuleX", "ExpAttr", "Src"]]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            targets = rulebox.collect_targets(rows, "", (focus.STAGE_EXPORT,))
        self.assertEqual(targets, [])
        self.assertIn("no export field id", out.getvalue())

    def test_row_position_map(self) -> None:
        rows = [
            ["Imp1", "R1", "InterA", "RuleX", "ExpA", "Src"],
            ["Imp2", "R2", "InterA", "RuleY", "ExpB", "Src"],
            ["Imp3", "R3", rulebox.PLACEHOLDER, "RuleZ", "ExpA", "Src"],
            ["Imp4", "R4", "InterB", "", "", ""],
        ]
        positions = rulebox.row_position_map(rows)
        self.assertEqual(positions[("intermediate", "intera")], 0)
        self.assertEqual(positions[("intermediate", "interb")], 3)
        self.assertEqual(positions[("export", "expa")], 0)
        self.assertEqual(positions[("export", "expb")], 1)
        self.assertEqual(rulebox.row_position_map(None), {})


class DbListParamTests(unittest.TestCase):
    def test_list_from_db_param_marked_and_roundtrips(self) -> None:
        form = (
            "<table><tr><td>Negative Blacklist</td><td>"
            '<select name="list" class="process-input list-from-db" '
            'set="90156"></select>'
            "</td></tr></table>"
        )
        html = focus_page(
            make_ul(
                "dataflow-ul-output",
                [make_box("9", form_html=form)],
            ),
            column_title("ExpAttr"),
        )
        box = rulebox.parse_focus_page(html)[0]
        param = box.params[0]
        self.assertEqual(param.kind, "select")
        self.assertEqual(param.value, "90156")
        self.assertEqual(param.options, ())
        self.assertEqual(param.db_list, "blacklist")
        serialized = box.to_dict()
        self.assertEqual(serialized["params"][0]["db_list"], "blacklist")
        loaded = rulebox.RuleBox.from_dict(serialized)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.params[0], param)

        plain_form = (
            "<table><tr><td>Mode</td><td>"
            '<select name="mode" class="process-input">'
            '<option value="first">First</option></select>'
            "</td></tr></table>"
        )
        plain_html = focus_page(
            make_ul(
                "dataflow-ul-output",
                [make_box("9", form_html=plain_form)],
            ),
            column_title("ExpAttr"),
        )
        plain = rulebox.parse_focus_page(plain_html)[0].params[0]
        self.assertEqual(plain.db_list, "")
        self.assertNotIn("db_list", rulebox.RuleBox.from_dict(
            rulebox.parse_focus_page(plain_html)[0].to_dict()
        ).to_dict()["params"][0])


class RuleBoxCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_rulebox_cache_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _box(self, attr: str = "ExpAttr", order: int = 1) -> rulebox.RuleBox:
        return rulebox.RuleBox(
            stage=focus.STAGE_EXPORT,
            attribute=attr,
            order=order,
            box_id="501",
            pid="p1",
            title="append_col",
            paused=False,
            segments=("seg",),
            schedule="Always execute",
            tags=("t1",),
            groups=("g1",),
            params=(
                rulebox.RuleBoxParam(
                    label="Mode",
                    name="mode",
                    kind="select",
                    value="Text After",
                    options=("First", "Text After"),
                ),
            ),
            display_title="Append Column",
            description="Desc <br> & bold",
        )

    def test_cache_roundtrip_and_version(self) -> None:
        path = self.tmp / "export" / "500.json"
        data = {"ExpAttr": [self._box()]}
        rulebox.save_cache(path, data)
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw[rulebox.CACHE_VERSION_KEY], rulebox.CACHE_VERSION)
        self.assertTrue(rulebox.cache_is_current(path))
        loaded = rulebox.load_cache(path)
        self.assertEqual(
            [b.to_dict() for b in loaded["ExpAttr"]],
            [self._box().to_dict()],
        )

        raw[rulebox.CACHE_VERSION_KEY] = rulebox.CACHE_VERSION - 1
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertFalse(rulebox.cache_is_current(path))

    def test_update_cache_merges_and_replaces(self) -> None:
        path = self.tmp / "intermediate" / "site_100.json"
        rulebox.save_cache(path, {"A": [self._box("A")]})
        rulebox.update_cache(path, {"B": [self._box("B")]})
        loaded = rulebox.load_cache(path)
        self.assertEqual(set(loaded), {"A", "B"})
        rulebox.update_cache(path, {"A": [self._box("A", order=2)]})
        loaded = rulebox.load_cache(path)
        self.assertEqual(loaded["A"][0].order, 2)
        self.assertIn("B", loaded)

    def test_update_cache_normalize_keys_merges_legacy_case_variants(self) -> None:
        path = self.tmp / "intermediate" / "site_103.json"
        rulebox.save_cache(path, {"Inter": [self._box("Inter", order=1)]})
        rulebox.update_cache(
            path,
            {"inter": [self._box("inter", order=2)]},
            normalize_keys=True,
        )
        loaded = rulebox.load_cache(path)
        self.assertEqual(set(loaded), {"inter"})
        self.assertEqual(loaded["inter"][0].order, 2)

    def test_update_cache_starts_fresh_from_stale_file(self) -> None:
        path = self.tmp / "intermediate" / "site_101.json"
        stale = {rulebox.CACHE_VERSION_KEY: 1, "Old": [self._box("Old").to_dict()]}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stale), encoding="utf-8")
        rulebox.update_cache(path, {"New": [self._box("New")]})
        loaded = rulebox.load_cache(path)
        self.assertEqual(set(loaded), {"New"})

    def test_cache_lock_is_stable_when_resolve_changes(self) -> None:
        # Windows 8.3 short paths (RUNNER~1) resolve differently before and
        # after the parent directory exists; the lock key must not depend on
        # Path.resolve().
        path = self.tmp / "intermediate" / "site_104.json"
        fake_a = self.tmp / "short" / path.name
        fake_b = self.tmp / "long" / path.name
        with mock.patch.object(Path, "resolve", side_effect=[fake_a, fake_b]):
            first = rulebox._cache_lock(path)
            second = rulebox._cache_lock(path)
        self.assertIs(first, second)
        with mock.patch.object(Path, "resolve", side_effect=[fake_a, fake_b]):
            self.assertEqual(
                rulebox._negative_path_key(path),
                rulebox._negative_path_key(path),
            )

    def test_update_cache_concurrent_writers_do_not_lose_updates(self) -> None:
        path = self.tmp / "intermediate" / "site_102.json"
        barrier = threading.Barrier(8)

        def writer(index: int) -> None:
            barrier.wait()
            rulebox.update_cache(path, {f"Attr{index}": [self._box(f"Attr{index}")]})

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        loaded = rulebox.load_cache(path)
        self.assertEqual(set(loaded), {f"Attr{i}" for i in range(8)})


class RuleBoxApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_rulebox_apply_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        rulebox.reset_negative_cache()
        self.sel = make_selection("600")
        self.auth = self.tmp / "auth.json"

    def _opts(self, **kwargs) -> PipelineOptions:
        return PipelineOptions(out_dir=self.tmp, **kwargs)

    def _write_html_for(self, channel_id: str, *field_names: str) -> Path:
        links = "".join(
            f'<a href="/index/slimedit/site/100/channel/{channel_id}/ef/c%3A{i}/focus/export"'
            f' title="{name}">x</a>'
            for i, name in enumerate(field_names, start=1)
        )
        path = self.tmp / "html" / f"slimedit_{channel_id}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(links, encoding="utf-8")
        return path

    def _write_html(self, *field_names: str) -> Path:
        return self._write_html_for("600", *field_names)

    def _result(self, rows, html_path: Path | None = None, channel_id: str = "600"):
        sel = self.sel if channel_id == "600" else make_selection(channel_id)
        return ChannelResult(
            selection=sel,
            html_path=html_path,
            rows=[list(r) for r in rows],
            has_export=True,
        )

    def test_empty_parse_is_not_cached_and_reported_as_failure(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        result = self._result(rows, self._write_html("ExpAttr"))
        opts = self._opts(rulebox_stages=("export",))

        def fake_pages(targets, *a, **k):
            return [(i, r, focus.FocusPage(r.target, html="<html>no list</html>")) for i, r in enumerate(targets)]

        out = io.StringIO()
        with mock.patch.object(rulebox.focus, "iter_requests", side_effect=fake_pages):
            with contextlib.redirect_stdout(out):
                rulebox.apply_one(result, opts, self.auth)

        cache = rulebox.export_cache_path(opts.rulebox_cache_dir, "600")
        self.assertFalse(cache.exists())
        self.assertEqual(result.ruleboxes, [])
        self.assertIn("not cached", out.getvalue())
        self.assertIn("no rulebox list containers", out.getvalue())
        self.assertIn("no column titles", out.getvalue())

    def test_non_empty_page_caches_and_populates(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        html_path = self._write_html("ExpAttr")
        page = focus_page(
            make_ul(
                "dataflow-ul-output",
                [
                    make_box(
                        box_id="9",
                        title_key="Some Box",
                        tooltip="Desc &lt;br&gt; &amp; <strong>bold</strong>",
                    )
                ],
            ),
            column_title("ExpAttr"),
        )
        opts = self._opts(rulebox_stages=("export",))
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(targets)],
        ) as fetch:
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(fetch.call_count, 1)
        cache = rulebox.export_cache_path(opts.rulebox_cache_dir, "600")
        self.assertTrue(rulebox.cache_is_current(cache))
        raw = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(raw[rulebox.CACHE_VERSION_KEY], rulebox.CACHE_VERSION)
        self.assertEqual(raw["ExpAttr"][0]["description"], "Desc <br> & bold")
        self.assertEqual(len(result.ruleboxes), 1)
        box = result.ruleboxes[0]
        self.assertEqual(box.stage, "export")
        self.assertEqual(box.attribute, "ExpAttr")
        self.assertEqual(box.display_title, "Some Box")
        self.assertEqual(box.description, "Desc <br> & bold")

        # Second run uses the cache without any fetch.
        cached_result = self._result(rows, html_path)
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("should use cached ruleboxes"),
        ):
            rulebox.apply_one(cached_result, opts, self.auth)
        self.assertEqual(len(cached_result.ruleboxes), 1)

        # refresh ignores the cache and fetches again.
        refreshed_result = self._result(rows, html_path)
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(targets)],
        ) as fetch2:
            rulebox.apply_one(refreshed_result, self._opts(rulebox_stages=("export",), refresh=True), self.auth)
        self.assertEqual(fetch2.call_count, 1)

    def test_db_list_param_resolves_name_and_keeps_cache_raw(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        html_path = self._write_html("ExpAttr")
        form = (
            "<table><tr><td>Negative Blacklist</td><td>"
            '<select name="list" class="process-input list-from-db" '
            'set="90156"></select>'
            "</td></tr></table>"
        )
        page = focus_page(
            make_ul(
                "dataflow-ul-output",
                [make_box("9", form_html=form)],
            ),
            column_title("ExpAttr"),
        )
        opts = self._opts(rulebox_stages=("export",))
        lists_path = rulebox_lists.lists_cache_path(
            opts.rulebox_cache_dir, "100"
        )
        rulebox_lists.save_lists(
            lists_path,
            "100",
            {"90156": {"name": "Own_Factory_SKU", "deleted": False}},
        )
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [
                (i, r, focus.FocusPage(r.target, html=page))
                for i, r in enumerate(targets)
            ],
        ):
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)

        param = next(p for p in result.ruleboxes[0].params if p.db_list)
        self.assertEqual(param.value, "Own_Factory_SKU")
        self.assertEqual(param.label, "Negative Blacklist")
        raw = json.loads(
            rulebox.export_cache_path(opts.rulebox_cache_dir, "600").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(raw["ExpAttr"][0]["params"][0]["value"], "90156")
        self.assertEqual(
            raw["ExpAttr"][0]["params"][0]["db_list"], "blacklist"
        )

        # Cached ruleboxes still resolve through the cached list mapping.
        cached_result = self._result(rows, html_path)
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("should use cached ruleboxes"),
        ):
            rulebox.apply_one(cached_result, opts, self.auth)
        cached_param = next(
            p for p in cached_result.ruleboxes[0].params if p.db_list
        )
        self.assertEqual(cached_param.value, "Own_Factory_SKU")

    def test_db_list_param_falls_back_to_id_without_mapping(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        html_path = self._write_html("ExpAttr")
        form = (
            "<table><tr><td>Negative Blacklist</td><td>"
            '<select name="list" class="process-input list-from-db" '
            'set="90156"></select>'
            "</td></tr></table>"
        )
        page = focus_page(
            make_ul(
                "dataflow-ul-output",
                [make_box("9", form_html=form)],
            ),
            column_title("ExpAttr"),
        )
        opts = self._opts(rulebox_stages=("export",))
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [
                (i, r, focus.FocusPage(r.target, html=page))
                for i, r in enumerate(targets)
            ],
        ):
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)
        param = next(p for p in result.ruleboxes[0].params if p.db_list)
        self.assertEqual(param.value, "90156")

    def test_db_list_param_fetches_once_when_live_token_present(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        html_path = self._write_html("ExpAttr")
        form = (
            "<table><tr><td>Negative Blacklist</td><td>"
            '<select name="list" class="process-input list-from-db" '
            'set="90156"></select>'
            "</td></tr></table>"
        )
        snapshot = (
            ("PHPSESSID", "rotated-id", "dataflow.productsup.com", "/"),
        )
        page_html = focus_page(
            '<input type="hidden" name="_token" value="tok123">',
            make_ul(
                "dataflow-ul-output",
                [make_box("9", form_html=form)],
            ),
            column_title("ExpAttr"),
        )
        opts = self._opts(rulebox_stages=("export",))
        fresh_fetch = mock.Mock(
            return_value={
                "90156": {"name": "Own_Factory_SKU", "deleted": False}
            }
        )
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [
                (
                    i,
                    r,
                    focus.FocusPage(
                        r.target, html=page_html, cookies=snapshot
                    ),
                )
                for i, r in enumerate(targets)
            ],
        ), mock.patch.object(
            rulebox_lists, "fetch_lists", fresh_fetch
        ):
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(fresh_fetch.call_count, 1)
        call_args = fresh_fetch.call_args.args
        self.assertEqual(call_args[0], "100")
        self.assertEqual(call_args[2], "tok123")
        self.assertEqual(fresh_fetch.call_args.kwargs.get("cookies"), snapshot)
        param = next(p for p in result.ruleboxes[0].params if p.db_list)
        self.assertEqual(param.value, "Own_Factory_SKU")
        lists_path = rulebox_lists.lists_cache_path(
            opts.rulebox_cache_dir, "100"
        )
        self.assertEqual(
            rulebox_lists.load_lists(lists_path),
            {"90156": {"name": "Own_Factory_SKU", "deleted": False}},
        )

    def test_apply_one_forwards_broad_attr_match(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        html_path = self._write_html("ExpAttr")
        page = focus_page(
            make_ul("dataflow-ul-output", [make_box("9")]),
            column_title("ExpAttr"),
        )
        opts = self._opts(
            rulebox_stages=("export",),
            rulebox_attrs=("attr",),
            rulebox_attr_match=rulebox.ATTR_MATCH_BROAD,
        )
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(targets)],
        ) as fetch:
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(result.ruleboxes), 1)
        self.assertEqual(result.ruleboxes[0].attribute, "ExpAttr")

    def test_export_page_bonus_intermediate_boxes_share_site_cache(self) -> None:
        rows = [["Imp1", "Rule", "Inter1", "ExpRule", "Exp1", "Main Source"]]
        html_path = self._write_html("Exp1")
        page = focus_page(
            make_ul("dataflow-ul-input", [make_box("11")]),
            column_title("Inter1", "Intermediate Column"),
            make_ul("dataflow-ul-output", [make_box("22")]),
            column_title("Exp1"),
        )
        opts = self._opts(rulebox_stages=("export", "intermediate"))
        calls = []

        def fake_pages(targets, *a, **k):
            calls.append([(r.target.stage, r.target.attr) for r in targets])
            return [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(targets)]

        with mock.patch.object(rulebox.focus, "iter_requests", side_effect=fake_pages):
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)

        self.assertEqual(calls, [[("export", "Exp1")]])
        self.assertEqual(
            [(b.stage, b.attribute, b.box_id) for b in result.ruleboxes],
            [("intermediate", "Inter1", "11"), ("export", "Exp1", "22")],
        )
        site_cache = rulebox.intermediate_cache_path(opts.rulebox_cache_dir, "100")
        self.assertTrue(rulebox.cache_is_current(site_cache))
        self.assertIn("inter1", rulebox.load_cache(site_cache))

        # Another channel on the same site reuses the intermediate cache.
        other_rows = [["Imp1", "Rule", "Inter1", "Main Source"]]
        other = self._result(
            other_rows, None, channel_id="601"
        )
        other.has_export = False
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("site intermediate cache should be reused"),
        ):
            rulebox.apply_one(
                other,
                self._opts(rulebox_stages=("intermediate",)),
                self.auth,
            )
        self.assertEqual([b.box_id for b in other.ruleboxes], ["11"])

    def test_export_bonus_cache_matches_intermediate_attr_case(self) -> None:
        rows = [["Imp1", "Rule", "inter1", "ExpRule", "Exp1", "Main Source"]]
        html_path = self._write_html("Exp1")
        page = focus_page(
            make_ul("dataflow-ul-input", [make_box("11")]),
            column_title("Inter1", "Intermediate Column"),
            make_ul("dataflow-ul-output", [make_box("22")]),
            column_title("Exp1"),
        )
        opts = self._opts(rulebox_stages=("export", "intermediate"))
        seen: list[list[tuple[str, str]]] = []

        def fake_pages(targets, *a, **k):
            seen.append([(r.target.stage, r.target.attr) for r in targets])
            return [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(targets)]

        with mock.patch.object(rulebox.focus, "iter_requests", side_effect=fake_pages):
            result = self._result(rows, html_path)
            rulebox.apply_one(result, opts, self.auth)

        # The bonus intermediate boxes title "Inter1" satisfy target "inter1"
        # without a second intermediate request.
        self.assertEqual(seen, [[("export", "Exp1")]])
        self.assertEqual([b.box_id for b in result.ruleboxes], ["11", "22"])
        site_cache = rulebox.intermediate_cache_path(opts.rulebox_cache_dir, "100")
        self.assertIn("inter1", rulebox.load_cache(site_cache))

    def test_intermediate_cache_loaded_from_legacy_mixed_case_keys(self) -> None:
        box = rulebox.RuleBox(
            stage="intermediate",
            attribute="Inter",
            order=1,
            box_id="31",
            pid="",
            title="t",
            paused=False,
            segments=(),
            schedule="",
            tags=(),
            groups=(),
            params=(),
        )
        opts = self._opts(rulebox_stages=("intermediate",))
        cache_path = rulebox.intermediate_cache_path(opts.rulebox_cache_dir, "100")
        rulebox.save_cache(cache_path, {"Inter": [box]})

        rows = [["Imp", "Rule", "INTER", "Main Source"]]
        result = self._result(rows)
        result.has_export = False
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("legacy cache should match case-insensitively"),
        ):
            rulebox.apply_one(result, opts, self.auth)
        self.assertEqual([b.box_id for b in result.ruleboxes], ["31"])

    def test_intermediate_pending_dedups_attr_case_variants(self) -> None:
        rows_upper = [["Imp", "Rule", "Inter", "Main Source"]]
        rows_lower = [["Imp", "Rule", "inter", "Main Source"]]
        r1 = self._result(rows_upper, channel_id="600")
        r2 = self._result(rows_lower, channel_id="601")
        r1.has_export = False
        r2.has_export = False
        opts = self._opts(rulebox_stages=("intermediate",))
        page = focus_page(
            make_ul("dataflow-ul-input", [make_box("77")]),
            column_title("Inter", "Intermediate Column"),
        )
        seen: list[list[tuple[str, str]]] = []

        def fake_fetch(requests, *args, **kwargs):
            seen.append([(r.target.stage, r.target.attr) for r in requests])
            return [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(requests)]

        with mock.patch.object(rulebox.focus, "iter_requests", side_effect=fake_fetch):
            rulebox.apply_many([r1, r2], opts, self.auth)

        self.assertEqual(seen, [[("intermediate", "Inter")]])
        self.assertEqual([b.box_id for b in r1.ruleboxes], ["77"])
        self.assertEqual([b.box_id for b in r2.ruleboxes], ["77"])

    def test_intermediate_only_fetches_missing_targets(self) -> None:
        rows = [["Imp", "Rule", "Inter", "Main Source"]]
        page = focus_page(
            make_ul("dataflow-ul-input", [make_box("31")]),
            column_title("Inter", "Intermediate Column"),
        )
        opts = self._opts(rulebox_stages=("intermediate",))
        result = self._result(rows)
        result.has_export = False
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda targets, *a, **k: [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(targets)],
        ) as fetch:
            rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual([b.box_id for b in result.ruleboxes], ["31"])
        site_cache = rulebox.intermediate_cache_path(opts.rulebox_cache_dir, "100")
        self.assertTrue(site_cache.exists())

    def test_ruleboxes_sorted_by_main_row_order(self) -> None:
        rows = [
            ["I1", "R1", "InterB", "Main Source"],
            ["I2", "Text Template", "InterA", "Main Source"],
        ]
        opts = self._opts(rulebox_stages=("intermediate",))
        boxes = {
            "InterB": [
                rulebox.RuleBox(
                    stage="intermediate", attribute="InterB", order=2,
                    box_id="b2", pid="", title="t", paused=False,
                    segments=(), schedule="", tags=(), groups=(), params=(),
                ),
                rulebox.RuleBox(
                    stage="intermediate", attribute="InterB", order=1,
                    box_id="b1", pid="", title="t", paused=False,
                    segments=(), schedule="", tags=(), groups=(), params=(),
                ),
            ],
            "InterA": [
                rulebox.RuleBox(
                    stage="intermediate", attribute="InterA", order=1,
                    box_id="a1", pid="", title="t", paused=False,
                    segments=(), schedule="", tags=(), groups=(), params=(),
                )
            ],
        }
        cache_path = rulebox.intermediate_cache_path(opts.rulebox_cache_dir, "100")
        rulebox.save_cache(cache_path, boxes)
        result = self._result(rows)
        result.has_export = False
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("all targets cached"),
        ):
            rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(
            [(b.attribute, b.order, b.box_id) for b in result.ruleboxes],
            [("InterB", 1, "b1"), ("InterB", 2, "b2"), ("InterA", 1, "a1")],
        )

    def test_disabled_stages_do_nothing(self) -> None:
        result = self._result([["Imp", "Rule", "Inter", "Main Source"]])
        result.has_export = False
        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=AssertionError("no stages")
        ):
            rulebox.apply_one(result, self._opts(rulebox_stages=()), self.auth)
        self.assertEqual(result.ruleboxes, [])

    def test_apply_many_dedups_intermediate_across_same_site_feeds(self) -> None:
        rows = [["Imp", "Rule", "Inter", "Main Source"]]
        r1 = self._result(rows, channel_id="600")
        r2 = self._result(rows, channel_id="601")
        r1.has_export = False
        r2.has_export = False
        opts = self._opts(rulebox_stages=("intermediate",))
        page = focus_page(
            make_ul("dataflow-ul-input", [make_box("77")]),
            column_title("Inter", "Intermediate Column"),
        )
        seen: list[list[tuple[str, str, str]]] = []
        events: list[tuple[int, int, int, int, str]] = []

        def fake_fetch(requests, *args, **kwargs):
            seen.append(
                [
                    (r.target.stage, r.target.attr, r.channel_id)
                    for r in requests
                ]
            )
            on_progress = kwargs.get("on_progress")
            if on_progress:
                for i in range(len(requests)):
                    on_progress(i + 1, len(requests))
            return [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(requests)]

        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=fake_fetch
        ):
            rulebox.apply_many(
                [r1, r2],
                opts,
                self.auth,
                progress=lambda *args: events.append(args),
            )

        self.assertEqual(
            seen, [[("intermediate", "Inter", "600")]]
        )
        self.assertEqual([b.box_id for b in r1.ruleboxes], ["77"])
        self.assertEqual([b.box_id for b in r2.ruleboxes], ["77"])
        self.assertEqual(events[-1][:4], (2, 2, 1, 1))
        self.assertEqual(
            sum(
                1
                for event in events
                if "box(es) for Channel" in event[4]
            ),
            2,
        )
        self.assertTrue(
            any("1 intermediate page(s) to fetch" in e[4] for e in events)
        )

    def test_export_requests_remain_per_channel(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        html1 = self._write_html_for("600", "ExpAttr")
        html2 = self._write_html_for("601", "ExpAttr")
        page = focus_page(
            make_ul("dataflow-ul-output", [make_box("88")]),
            column_title("ExpAttr"),
        )
        seen: list[list[tuple[str, str, str]]] = []

        def fake_fetch(requests, *args, **kwargs):
            seen.append(
                [
                    (r.target.stage, r.target.attr, r.channel_id)
                    for r in requests
                ]
            )
            return [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(requests)]

        r1 = self._result(rows, html1, channel_id="600")
        r2 = self._result(rows, html2, channel_id="601")
        opts = self._opts(rulebox_stages=("export",))
        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=fake_fetch
        ):
            rulebox.apply_many([r1, r2], opts, self.auth)

        self.assertEqual(
            seen,
            [[("export", "ExpAttr", "600"), ("export", "ExpAttr", "601")]],
        )
        self.assertEqual([b.box_id for b in r1.ruleboxes], ["88"])
        self.assertEqual([b.box_id for b in r2.ruleboxes], ["88"])

    def test_empty_intermediate_page_is_skipped_by_short_term_cache(self) -> None:
        rows = [["Imp", "Rule", "Inter", "Main Source"]]
        opts = self._opts(rulebox_stages=("intermediate",))
        r1 = self._result(rows)
        r1.has_export = False

        def empty_fetch(requests, *args, **kwargs):
            return [(i, r, focus.FocusPage(r.target, html="<html>no list</html>")) for i, r in enumerate(requests)]

        out1 = io.StringIO()
        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=empty_fetch
        ) as fetch1:
            with contextlib.redirect_stdout(out1):
                rulebox.apply_one(r1, opts, self.auth)
        self.assertEqual(fetch1.call_count, 1)
        self.assertIn("no rulebox list containers", out1.getvalue())
        self.assertIn("not cached", out1.getvalue())
        self.assertEqual(r1.ruleboxes, [])
        self.assertEqual(r1.empty_ruleboxes, {("intermediate", "inter")})

        r2 = self._result(rows, channel_id="601")
        r2.has_export = False
        out2 = io.StringIO()
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("recent empty page should be skipped"),
        ) as fetch2:
            with contextlib.redirect_stdout(out2):
                rulebox.apply_one(r2, opts, self.auth)
        self.assertEqual(fetch2.call_count, 0)
        self.assertIn("skipped 1 intermediate page", out2.getvalue())
        self.assertIn("1 page(s) failed", out2.getvalue())
        self.assertEqual(r2.ruleboxes, [])
        self.assertEqual(r2.empty_ruleboxes, {("intermediate", "inter")})

        # --refresh bypasses the short-term negative cache.
        r3 = self._result(rows, channel_id="602")
        r3.has_export = False
        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=empty_fetch
        ) as fetch3:
            with contextlib.redirect_stdout(io.StringIO()):
                rulebox.apply_one(
                    r3,
                    self._opts(rulebox_stages=("intermediate",), refresh=True),
                    self.auth,
                )
        self.assertEqual(fetch3.call_count, 1)

    def test_confirmed_empty_targets_are_recorded_for_error_connection(self) -> None:
        rows = [["Imp", "Rule", "Inter", "ExpRule", "ExpAttr", "Main Source"]]
        opts = self._opts(rulebox_stages=("export", "intermediate"))
        result = self._result(rows, self._write_html("ExpAttr"))

        def empty_fetch(requests, *args, **kwargs):
            return [
                (i, r, focus.FocusPage(r.target, html="<html>no list</html>"))
                for i, r in enumerate(requests)
            ]

        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(
                rulebox.focus, "iter_requests", side_effect=empty_fetch
            ):
                rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(
            result.empty_ruleboxes,
            {("export", "expattr"), ("intermediate", "inter")},
        )

    def test_fetch_errors_do_not_mark_error_connection(self) -> None:
        rows = [["Imp", "Rule", "Inter", "Main Source"]]
        opts = self._opts(rulebox_stages=("intermediate",))
        result = self._result(rows)
        result.has_export = False

        def failing_fetch(requests, *args, **kwargs):
            return [
                (i, r, focus.FocusPage(r.target, error="HTTP 500"))
                for i, r in enumerate(requests)
            ]

        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(
                rulebox.focus, "iter_requests", side_effect=failing_fetch
            ):
                rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(result.empty_ruleboxes, set())

    def test_empty_intermediate_result_persists_across_runs(self) -> None:
        rows = [["Imp", "Rule", "Inter", "Main Source"]]
        opts = self._opts(rulebox_stages=("intermediate",))
        site_cache = rulebox.intermediate_cache_path(
            opts.rulebox_cache_dir, "100"
        )
        sidecar = site_cache.with_name("site_100.empty.json")

        def empty_fetch(requests, *args, **kwargs):
            return [(i, r, focus.FocusPage(r.target, html="<html>no list</html>")) for i, r in enumerate(requests)]

        r1 = self._result(rows)
        r1.has_export = False
        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=empty_fetch
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                rulebox.apply_one(r1, opts, self.auth)
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertIn("inter", data["entries"])

        # A fresh process (empty in-memory cache) skips the page thanks to
        # the persisted sidecar, even for another feed on the same site and
        # an attribute name with different casing.
        rulebox.reset_negative_cache()
        rows_lower = [["Imp", "Rule", "inter", "Main Source"]]
        r2 = self._result(rows_lower, channel_id="601")
        r2.has_export = False
        out2 = io.StringIO()
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("persisted empty page should be skipped"),
        ) as fetch2:
            with contextlib.redirect_stdout(out2):
                rulebox.apply_one(r2, opts, self.auth)
        self.assertEqual(fetch2.call_count, 0)
        self.assertIn("skipped 1 intermediate page", out2.getvalue())
        self.assertEqual(r2.ruleboxes, [])

        # A successful --refresh result clears the sidecar entry and is
        # reused from the normal cache afterwards, regardless of attr case.
        page = focus_page(
            make_ul("dataflow-ul-input", [make_box("77")]),
            column_title("Inter", "Intermediate Column"),
        )
        r3 = self._result(rows_lower, channel_id="602")
        r3.has_export = False
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=lambda reqs, *a, **k: [(i, r, focus.FocusPage(r.target, html=page)) for i, r in enumerate(reqs)],
        ) as fetch3:
            with contextlib.redirect_stdout(io.StringIO()):
                rulebox.apply_one(
                    r3,
                    self._opts(rulebox_stages=("intermediate",), refresh=True),
                    self.auth,
                )
        self.assertEqual(fetch3.call_count, 1)
        self.assertEqual([b.box_id for b in r3.ruleboxes], ["77"])
        self.assertFalse(sidecar.exists())

        r4 = self._result(rows, channel_id="603")
        r4.has_export = False
        with mock.patch.object(
            rulebox.focus,
            "iter_requests",
            side_effect=AssertionError("parsed cache should be reused"),
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                rulebox.apply_one(r4, opts, self.auth)
        self.assertEqual([b.box_id for b in r4.ruleboxes], ["77"])

    def test_site_rule_mapping_scope_fetches_both_stages_only_for_retained_chains(self) -> None:
        from core.connections import ConnectionMap, STATUS_MAIN, STATUS_SUB

        rows = [
            ["ImpKeep", "Rule1", "InterKeep", "ER1", "ExpKeep", "Main Source"],
            ["ImpOther", "Rule2", "InterOther", "ER2", "ExpOther", "Main Source"],
            ["ImpSub", "Rule3", "InterSub", "ER3", "ExpSub", "Main Source"],
        ]
        cm = ConnectionMap(
            import_links={
                ("ImpKeep", "InterKeep"): STATUS_MAIN,
                ("ImpSub", "InterSub"): STATUS_MAIN,
            },
            export_links={
                ("InterKeep", "ExpKeep"): STATUS_MAIN,
                ("InterSub", "ExpSub"): STATUS_SUB,
            },
        )
        html_path = self._write_html("ExpKeep", "ExpOther", "ExpSub")
        result = self._result(rows, html_path)
        result.connections = cm
        opts = self._opts(
            rulebox_stages=("export",),
            site_rule_mapping_only=True,
            rulebox_attrs=("expkeep",),
            rulebox_attr_match="exact",
        )
        requested: list[tuple[str, str]] = []

        def fake_pages(targets, *args, **kwargs):
            pages = []
            for i, req in enumerate(targets):
                target = req.target
                requested.append((target.stage, target.attr))
                if target.stage == "export":
                    page = focus_page(
                        make_ul(
                            "dataflow-ul-output",
                            [make_box(box_id=f"e-{target.attr}")],
                        ),
                        column_title(target.attr),
                    )
                else:
                    page = focus_page(
                        make_ul(
                            "dataflow-ul-input",
                            [make_box(box_id=f"i-{target.attr}")],
                        ),
                        column_title(target.attr, "Intermediate Column"),
                    )
                pages.append(
                    (i, req, focus.FocusPage(target, html=page))
                )
            return pages

        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=fake_pages
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                rulebox.apply_one(result, opts, self.auth)
        self.assertEqual(
            set(requested),
            {("export", "ExpKeep"), ("intermediate", "InterKeep")},
        )
        self.assertEqual(
            {(box.stage, box.attribute) for box in result.ruleboxes},
            {("export", "ExpKeep"), ("intermediate", "InterKeep")},
        )

    def test_no_targets_logs_and_skips_network(self) -> None:
        result = self._result([["Imp", "", "Inter", "Main Source"]])
        result.has_export = False
        out = io.StringIO()
        with mock.patch.object(
            rulebox.focus, "iter_requests", side_effect=AssertionError("no targets")
        ):
            with contextlib.redirect_stdout(out):
                rulebox.apply_one(
                    result,
                    self._opts(rulebox_stages=("intermediate",)),
                    self.auth,
                )
        self.assertEqual(result.ruleboxes, [])
        self.assertIn("no matching attributes", out.getvalue())


if __name__ == "__main__":
    unittest.main()
