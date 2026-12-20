from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import attInvestigator as ai
from core import connections, parser

SEP = "\x1f"


def source_li(name: str, field: str, downstream: tuple[str, ...] = ()) -> str:
    return (
        '<li class="list-field source-field"'
        f' search="{name}" connection="{SEP.join(downstream)}"'
        f' field="{field}" data-name="{name}">x\n</li>'
    )


def inter_li(
    name: str,
    field: str,
    upstream: tuple[str, ...] | None = None,
    *,
    body: str = "",
    extra_attrs: str = "",
) -> str:
    conn_attr = (
        "" if upstream is None else f' connection="{SEP.join(upstream)}"'
    )
    return (
        '<li class="list-field intermediate-field"'
        f'{conn_attr} search="{name}" field="{field}" data-name="{name}"'
        f"{extra_attrs}>{body}</li>"
    )


def export_li(
    name: str,
    field: str,
    upstream: tuple[str, ...] | None = None,
    *,
    body: str = "",
    extra_attrs: str = "",
) -> str:
    conn_attr = (
        "" if upstream is None else f' connection="{SEP.join(upstream)}"'
    )
    return (
        '<li class="list-field export-field"'
        f'{conn_attr} search="{name}" field="{field}" data-name="{name}"'
        f"{extra_attrs}>{body}</li>"
    )


class ExplicitConnectionParsingTests(unittest.TestCase):
    def test_intermediate_read_ignores_downstream_output_div(self) -> None:
        body = (
            '<div class="connection-input input-intermediate"'
            ' field="i1" connection="" steps="0" boxes="Input"></div>'
            '<div class="connection-output output-intermediate"'
            ' field="i1" name="Inter" connection="c:downstream"></div>'
        )
        section = inter_li("Inter", "i1", upstream=(), body=body)

        parsed = ai.IntermediateParser().read(section)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][2], " ")  # not the downstream field id
        links = ai.IntermediateParser().read_links(section)
        self.assertEqual(links, [("Inter", "i1", ())])

        cmap = connections.from_sections(
            source_li("Imp", "s1"), section, "", False
        )
        self.assertEqual(cmap.import_links, {})

    def test_connection_input_fallback_when_li_attr_missing(self) -> None:
        body = (
            '<div class="connection-input input-intermediate"'
            f' connection="{SEP.join(("s1", "s2"))}"></div>'
        )
        section = inter_li("Inter", "i1", upstream=None, body=body)

        parsed = ai.IntermediateParser().read(section)
        self.assertEqual(parsed[0][2], "s1 & s2")
        self.assertEqual(
            ai.IntermediateParser().read_links(section),
            [("Inter", "i1", ("s1", "s2"))],
        )

    def test_li_connection_wins_regardless_of_attribute_order(self) -> None:
        section = (
            '<li class="list-field intermediate-field" field="i1"'
            f' data-name="Inter" search="Inter" connection="{SEP.join(("s1",))}">'
            '<div class="connection-input" connection="s:other"></div></li>'
        )
        self.assertEqual(
            ai.IntermediateParser().read_links(section),
            [("Inter", "i1", ("s1",))],
        )

    def test_export_parser_reads_explicit_li_connection(self) -> None:
        body = (
            '<div class="connection-output output-target"'
            ' connection="c:downstream"></div>'
        )
        section = export_li("Exp", "e1", upstream=(), body=body)
        parsed = ai.ExportParser().read(section)
        self.assertEqual(parsed[0][2], " ")
        self.assertEqual(ai.ExportParser().read_links(section), [("Exp", "e1", ())])

    def test_import_parser_reads_explicit_li_connection(self) -> None:
        section = source_li("Imp", "s1", ("i1", "i2"))
        self.assertEqual(ai.ImportParser().read(section), [("Imp", "i1 & i2")])
        self.assertEqual(
            ai.ImportParser().read_links(section),
            [("Imp", "s1", ("i1", "i2"))],
        )


class ConnectionMapTests(unittest.TestCase):
    def test_main_sub_and_warning_classification(self) -> None:
        sources = "".join(
            [
                source_li("ImpMain", "s1"),
                source_li("ImpSub", "s2"),
                source_li("[Column not defined]", "[Column not defined]"),
            ]
        )
        inters = "".join(
            [
                inter_li("InterA", "i1", ("s1", "s2")),
                inter_li("InterWarn", "i2", ("s2", "[Column not defined]")),
                inter_li("InterGhost", "i3", ("ghost", "s1")),
            ]
        )
        exports = "".join(
            [
                export_li("ExpA", "e1", ("i1", "i2")),
                export_li("ExpBad", "e2", ("ghost",)),
            ]
        )
        cmap = connections.from_sections(sources, inters, exports, True)

        self.assertEqual(cmap.import_status("ImpMain", "InterA"), "Main")
        self.assertEqual(cmap.import_status("ImpSub", "InterA"), "Sub")
        self.assertEqual(cmap.import_status("ImpSub", "InterWarn"), "Main")
        self.assertEqual(
            cmap.import_status("[Column not defined]", "InterWarn"),
            "Warning Connection",
        )
        # Unresolved field id is treated as a warning too.
        self.assertEqual(cmap.import_status("ghost", "InterGhost"), "Warning Connection")
        self.assertEqual(cmap.import_status("ImpMain", "InterGhost"), "Sub")
        self.assertIsNone(cmap.import_status("ImpMain", "Missing"))

        self.assertEqual(cmap.export_status("InterA", "ExpA"), "Main")
        self.assertEqual(cmap.export_status("InterWarn", "ExpA"), "Sub")
        self.assertEqual(cmap.export_status("ghost", "ExpBad"), "Warning Connection")
        self.assertIsNone(cmap.export_status("InterA", "ExpBad"))

    def test_source_output_only_edge_is_sub(self) -> None:
        sources = source_li("ImpMain", "s1") + source_li("ImpExtra", "s2", ("i1",))
        inters = inter_li("Inter", "i1", ("s1",))
        cmap = connections.from_sections(sources, inters, "", False)
        self.assertEqual(cmap.import_status("ImpMain", "Inter"), "Main")
        # Listed only in the source's downstream list (drawn as a non-main
        # line by the frontend): Sub.
        self.assertEqual(cmap.import_status("ImpExtra", "Inter"), "Sub")

    def test_entity_encoded_names_are_decoded(self) -> None:
        sources = source_li("Imp &amp; Co", "s1")
        inters = inter_li("foo&#x20;bar", "i1", ("s1",))
        exports = export_li("Exp &amp; Co", "e1", ("i1",))
        cmap = connections.from_sections(sources, inters, exports, True)
        self.assertEqual(cmap.import_status("Imp & Co", "foo bar"), "Main")
        self.assertEqual(cmap.export_status("foo bar", "Exp & Co"), "Main")

    def test_no_export_section_skips_export_links(self) -> None:
        cmap = connections.from_sections(
            source_li("Imp", "s1"),
            inter_li("Inter", "i1", ("s1",)),
            export_li("Exp", "e1", ("i1",)),
            False,
        )
        self.assertEqual(cmap.import_status("Imp", "Inter"), "Main")
        self.assertEqual(cmap.export_links, {})


class ParsePageConnectionTests(unittest.TestCase):
    def test_parse_page_attaches_connections_and_parse_html_is_compatible(self) -> None:
        html = (
            "<html><body><table><tr>"
            '<td class="source-columns">'
            + source_li("Imp1", "s1", ("i1",))
            + source_li("Imp2", "s2", ("i1",))
            + "</td>"
            '<td class="intermediate-columns">'
            + inter_li("Inter1", "i1", ("s1", "s2"))
            + "</td>"
            '<td class="export-columns">'
            + export_li("Exp1", "e1", ("i1",))
            + "</td>"
            "</tr></table></body></html>"
        )
        tmp = Path(tempfile.mkdtemp(prefix="amg_conn_parser_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(tmp, ignore_errors=True)
        )
        path = tmp / "page.txt"
        path.write_text(html, encoding="utf-8")

        page = parser.parse_page(path)
        self.assertTrue(page.has_export)
        self.assertEqual(
            page.rows,
            [
                ["Imp1", "", "Inter1", "", "Exp1", "Main Source"],
                ["Imp2", "", "Inter1", "", "Exp1", "Main Source"],
            ],
        )
        self.assertIsNotNone(page.connections)
        self.assertEqual(page.connections.import_status("Imp1", "Inter1"), "Main")
        self.assertEqual(page.connections.import_status("Imp2", "Inter1"), "Sub")
        self.assertEqual(page.connections.export_status("Inter1", "Exp1"), "Main")

        rows, has_export = parser.parse_html(path)
        self.assertEqual(rows, page.rows)
        self.assertEqual(has_export, True)


if __name__ == "__main__":
    unittest.main()
