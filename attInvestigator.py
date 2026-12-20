import os
import re
import time
from collections import defaultdict
from datetime import datetime
from html import unescape
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill


def replace_separator(words: str) -> str:
    """replace the "\x1f" separator with " & " """
    return words.replace("\x1f", " & ")


CONNECTION_SEPARATOR = "\x1f"

_ATTR_CONN_RE = re.compile(r'(?<![\w-])connection="([^"]*)"')
_ATTR_FIELD_RE = re.compile(r'(?<![\w-])field="([^"]*)"')
_DIV_TAG_RE = re.compile(r'<div\b[^>]*>')


def _tag_attr(tag: str, name: str) -> str | None:
    """Return the raw value of a double-quoted attribute on one tag."""
    match = re.search(
        r'(?<![\w-])' + re.escape(name) + r'="([^"]*)"',
        tag,
    )
    return match.group(1) if match else None


def _open_tag(block: str) -> str:
    """Return the opening tag of an <li> block (inclusive of '>')."""
    end = block.find(">")
    return block[: end + 1] if end != -1 else block


def _split_connection_tokens(value: str | None) -> tuple[str, ...]:
    """Split a raw connection attribute on the unit separator."""
    if not value:
        return ()
    return tuple(token for token in value.split(CONNECTION_SEPARATOR) if token)


def _explicit_connection(block: str, fallback_class: str = "") -> str:
    """Read a field's input connection explicitly from its own markup.

    The ``<li>``'s own ``connection`` attribute is authoritative. Only when
    that attribute is missing or empty do we fall back to a descendant
    ``div`` carrying `fallback_class` (``connection-input`` for
    intermediate/export columns, ``connection-output`` for source
    columns). This avoids matching unrelated deeper elements such as the
    downstream ``connection-output`` div when the list is empty.
    """
    li_tag = _open_tag(block)
    own = _ATTR_CONN_RE.search(li_tag)
    if own and own.group(1):
        return own.group(1)
    if fallback_class:
        for match in _DIV_TAG_RE.finditer(block):
            tag = match.group(0)
            classes = (_tag_attr(tag, "class") or "").split()
            if fallback_class not in classes:
                continue
            found = _ATTR_CONN_RE.search(tag)
            if found and found.group(1):
                return found.group(1)
    return own.group(1) if own else ""


def _read_field_links(
    section: str,
    class_token: str,
    name_attr: str,
    fallback_class: str,
) -> list[tuple[str, str, tuple[str, ...]]]:
    """Extract (attribute_name, field_id, connection_tokens) per field li.

    Field list entries are matched by their class token and read from the
    opening ``<li>`` tag (and, for connections, the explicit helper above),
    never by the DOM position of a ``connection`` attribute.
    """
    pattern = re.compile(
        r'<li\b[^>]*\bclass="[^"]*\b'
        + re.escape(class_token)
        + r'\b[^"]*"[^>]*>.*?</li>',
        re.DOTALL,
    )
    links: list[tuple[str, str, tuple[str, ...]]] = []
    for match in pattern.finditer(section):
        block = match.group(0)
        tag = _open_tag(block)
        name = _tag_attr(tag, name_attr)
        if name is None:
            continue
        field_match = _ATTR_FIELD_RE.search(tag)
        field_id = field_match.group(1) if field_match else ""
        raw_connection = _explicit_connection(block, fallback_class)
        links.append(
            (name, field_id, _split_connection_tokens(raw_connection))
        )
    return links


def rank_rules(rules: str) -> str:
    """rank the rules provided by parameters with 1.2.3...sign"""
    if len(rules.split(",")) >= 2:
        processed_rules = ""
        for rule_index in range(0, len(rules.split(","))):
            processed_rules += f'{rule_index+1}.{rules.split(",")[rule_index]}\n'
        return processed_rules.rstrip()
    else:
        return rules


def apply_paused(rules: str, paused_states: list) -> str:
    """Append (🚫Paused) to each rule whose paused flag equals "1".

    The paused list may carry one extra leading element (the "Input" slot
    which is not an actual rule), so both alignments are handled.
    """
    if not rules or not paused_states:
        return rules

    rule_lines = rules.split("\n")
    offset = len(paused_states) - len(rule_lines)
    marked = []

    for idx, rule in enumerate(rule_lines):
        if offset in (0, 1) and (idx + offset) < len(paused_states):
            flag = paused_states[idx + offset]
        else:
            flag = "0"

        marked.append(f"{rule}(🚫Paused)" if flag == "1" else rule)

    return "\n".join(marked)


class PageSplitter:
    """Split a slimedit page HTML into the import, intermediate and export
    sections using the <td> class markers.
    """

    IMPORT_MARKER = "source-columns"
    INTER_MARKER = "intermediate-columns"
    EXPORT_MARKER = "export-columns"

    @staticmethod
    def _find_td_start(html: str, marker: str) -> int:
        """Return the index of the '<td' whose class contains the marker."""
        pos = html.find(marker)

        if pos == -1:
            return -1

        td_pos = html.rfind("<td", 0, pos)

        return td_pos if td_pos != -1 else pos

    @staticmethod
    def _collapse_tag_whitespace(tag: str) -> str:
        """Collapse whitespace between attributes, never inside quoted values."""
        out: list[str] = []
        quote: str | None = None
        pending_space = False
        for ch in tag:
            if quote is not None:
                out.append(ch)
                if ch == quote:
                    quote = None
                continue

            if ch in ('"', "'"):
                if pending_space and out and out[-1] not in ("<", " "):
                    out.append(" ")
                pending_space = False
                quote = ch
                out.append(ch)
            elif ch.isspace():
                pending_space = True
            else:
                if pending_space:
                    if out and out[-1] not in ("<", " "):
                        out.append(" ")
                    pending_space = False
                out.append(ch)
        return "".join(out)

    @staticmethod
    def _normalize_html(html: str) -> str:
        """
        Match the whitespace shape of browser-serialized HTML.

        Server responses wrap <li ...> attribute lists and sibling tags
        across lines, while several parser patterns assume a single line
        (e.g. ``connection="..." field="..."`` and ``</li><li ...``).
        Collapsing whitespace inside tags (outside quoted values) and
        between adjacent tags keeps the regexes stable for both raw and
        rendered HTML without touching the ``\\x1f`` connection separator.
        """
        out: list[str] = []
        i = 0
        n = len(html)
        while i < n:
            if html[i] != "<":
                out.append(html[i])
                i += 1
                continue
            j = i + 1
            quote: str | None = None
            while j < n:
                ch = html[j]
                if quote is not None:
                    if ch == quote:
                        quote = None
                elif ch in ('"', "'"):
                    quote = ch
                elif ch == ">":
                    break
                j += 1
            if j < n and html[j] == ">":
                out.append(PageSplitter._collapse_tag_whitespace(html[i : j + 1]))
                i = j + 1
            else:
                out.append(html[i:])
                break
        return re.sub(r">[ \t\r\n]+<", "><", "".join(out))

    def split(self, html: str):
        """Return (import_section, inter_section, export_section, has_export).

        When the export section is missing, it is returned as an empty
        string and has_export is False.
        """
        html = self._normalize_html(html)
        idx_import = self._find_td_start(
            html,
            self.IMPORT_MARKER,
        )
        idx_inter = self._find_td_start(
            html,
            self.INTER_MARKER,
        )
        idx_export = self._find_td_start(
            html,
            self.EXPORT_MARKER,
        )

        if idx_import == -1 or idx_inter == -1:
            raise ValueError(
                "HTML does not contain the import / intermediate sections "
                "(source-columns / intermediate-columns)."
            )

        import_section = html[idx_import:idx_inter]

        if idx_export == -1:
            return import_section, html[idx_inter:], "", False

        return (
            import_section,
            html[idx_inter:idx_export],
            html[idx_export:],
            True,
        )


class ImportParser:
    """Extract attributes, connections and data source info from the
    import section of a slimedit page.
    """

    def __init__(self):
        self.field_pattern = r'(?<=field=").+?(?=")'
        self.attr_pattern = r'(?<=data-name=").+?(?=")'
        self.item_pattern = r'(?<=<li class="list-field source-field).+(?=>)'
        # Tooltips moved from data-original-title (browser-rendered DOM) to
        # title (raw server HTML). Accept both; negative lookbehind avoids
        # matching the "title=" inside "data-original-title=".
        self.tooltip_pattern = re.compile(
            r'(?<![\w-])(?:data-original-title|title)\s*=\s*"([^"]*)"'
        )
        # Missing columns are flagged with missing="1" / .missing-column on
        # the current build; keep the older Warning tooltip as fallback.
        self.warning_pattern = re.compile(
            r'\bmissing="(?!")'
            r'|class="[^"]*\bmissing-column\b'
            r'|&lt;strong&gt;Warning&lt;/strong&gt;'
        )

    @staticmethod
    def _clean_source_note(raw_note: str) -> str:
        """Decode HTML entities/tags in an additional-source tooltip."""
        text = raw_note or ""
        for _ in range(3):
            decoded = unescape(text)
            if decoded == text:
                break
            text = decoded
        text = re.sub(
            r"<br\s*/?>\s*Additional\s*-\s*",
            ";",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"<br\s*/?>", ";", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        parts = [part.strip() for part in text.split(";") if part.strip()]
        return ";".join(parts)

    def read(self, section: str) -> list:
        """Return [(attr_name, connection_str), ...].

        Import attributes without a connection are retained with a blank
        connection so they can still be included in the final report.
        """
        items = re.findall(self.item_pattern, section)
        result = []

        for item in items:
            attr_match = re.search(
                self.attr_pattern,
                item,
            )

            if not attr_match:
                continue

            # Read the connection explicitly from this field's own <li>
            # opening tag; never scan the whole item for a later element.
            head = item.split(">", 1)[0]
            conn_match = _ATTR_CONN_RE.search(head)
            connection = (
                replace_separator(conn_match.group(1))
                if conn_match and conn_match.group(1)
                else " "
            )

            result.append(
                (
                    attr_match.group(0),
                    connection,
                )
            )

        return result

    def read_links(self, section: str) -> list[tuple[str, str, tuple[str, ...]]]:
        """Return (attr_name, field_id, downstream_field_ids) per source."""
        return _read_field_links(
            section, "source-field", "data-name", "connection-output"
        )

    def read_additional(self, section: str) -> list:
        """Return [(attr_name, source_note), ...] for additional sources.

        Each source column carries its extra data sources in a tooltip on the
        ellipsis icon. Multiple sources are separated by
        ``<br/>Additional - `` (entity-escaped in raw HTML).
        """
        items = re.findall(self.item_pattern, section)
        result = []
        seen = set()

        for item in items:
            attr_match = re.search(self.attr_pattern, item)

            if not attr_match:
                continue

            attr_name = attr_match.group(0)
            notes = []

            for value in self.tooltip_pattern.findall(item):
                if "Additional - " not in value:
                    continue

                raw_note = value.split("Additional - ", 1)[1]
                clean = self._clean_source_note(raw_note)

                if clean:
                    notes.append(clean)

            if not notes:
                continue

            note = ";".join(dict.fromkeys(notes))
            key = (attr_name, note)

            if key in seen:
                continue

            seen.add(key)
            result.append(key)

        return result

    def read_missing(self, section: str) -> list:
        """Return attr names whose import cell is flagged as missing."""
        items = re.findall(self.item_pattern, section)
        result = []

        for item in items:
            if not self.warning_pattern.search(item):
                continue

            attr_match = re.search(self.attr_pattern, item)

            if attr_match:
                result.append(attr_match.group(0))

        return result


class IntermediateParser:
    """Extract attributes and rules from the intermediate section."""

    def __init__(self):
        self.attr_pattern = r'(?<=search=").+?(?=")'
        self.field_pattern = r'(?<=field=").+?(?=")'
        self.rbox_pattern = r'(?<=boxes-orig=")[^"]+(?=")'
        self.pause_pattern = r'(?<=boxes-paused=").+' r'(?=" boxes-paused-orig=)'
        self.item_pattern = r'<li class="list-field intermediate-field.*?</li>'

    def read(self, section: str) -> list:
        """Return (attr, field, connections, rules, paused) tuples.

        The connection attribute is read explicitly from this field's own
        <li> opening tag; only when that attribute is missing or empty does
        it fall back to a descendant "connection-input" div. Downstream
        "connection-output" divs are never scanned, so an empty list cannot
        leak another column's link. Field is always captured so an
        intermediate without a connection can still be matched by its id.
        """
        items = re.findall(
            self.item_pattern,
            section,
            flags=re.DOTALL,
        )
        result = []

        for item in items:
            attr_match = re.search(
                self.attr_pattern,
                item,
            )

            if not attr_match:
                continue

            attr_name = attr_match.group(0)

            field_match = re.search(
                self.field_pattern,
                item,
            )
            field_value = field_match.group(0) if field_match else " "

            raw_connection = _explicit_connection(item, "connection-input")
            if not raw_connection:
                result.append(
                    (
                        attr_name,
                        field_value,
                        " ",
                        " ",
                        [],
                    )
                )
                continue

            rbox_match = re.search(
                self.rbox_pattern,
                item,
            )
            pause_match = re.search(
                self.pause_pattern,
                item,
            )

            rules = ""

            if rbox_match:
                rules = rank_rules(
                    re.sub(
                        r"(Input,|Input)",
                        "",
                        rbox_match.group(0),
                    )
                )

            paused = pause_match.group(0).split(",") if pause_match else []

            result.append(
                (
                    attr_name,
                    field_value,
                    replace_separator(raw_connection),
                    rules,
                    paused,
                )
            )

        return result

    def read_links(self, section: str) -> list[tuple[str, str, tuple[str, ...]]]:
        """Return (attr_name, field_id, upstream_field_ids) per intermediate."""
        return _read_field_links(
            section, "intermediate-field", "search", "connection-input"
        )


class ExportParser:
    """Extract attributes and rules from the export section."""

    def __init__(self):
        self.attr_pattern = r'(?<=data-name=").+?(?=")'
        self.field_pattern = r'(?<=field=").+?(?=")'
        self.rbox_pattern = r'(?<=boxes-orig=")[^"]+(?=")'
        self.pause_pattern = r'(?<=boxes-paused=").+' r'(?=" boxes-paused-orig=)'
        self.item_pattern = r'<li class="list-field export-field.*?</li>'

    def read(self, section: str) -> list:
        """Return (attr, field, connections, rules, paused) tuples.

        Exports without a connection are kept with connection " " so they
        can be reported as standalone entries at the end of the report.
        """
        items = re.findall(
            self.item_pattern,
            section,
            flags=re.DOTALL,
        )
        result = []

        for item in items:
            attr_match = re.search(
                self.attr_pattern,
                item,
            )
            field_match = re.search(
                self.field_pattern,
                item,
            )

            if not (attr_match and field_match):
                continue

            rbox_match = re.search(
                self.rbox_pattern,
                item,
            )
            pause_match = re.search(
                self.pause_pattern,
                item,
            )

            rules = ""

            if rbox_match:
                rules = rank_rules(
                    re.sub(
                        r"(Input,|Input)",
                        "",
                        rbox_match.group(0),
                    )
                )

            paused = pause_match.group(0).split(",") if pause_match else []

            raw_connection = _explicit_connection(item, "connection-input")
            conn_value = (
                replace_separator(raw_connection) if raw_connection else " "
            )

            result.append(
                (
                    attr_match.group(0),
                    field_match.group(0),
                    conn_value,
                    rules,
                    paused,
                )
            )

        return result

    def read_links(self, section: str) -> list[tuple[str, str, tuple[str, ...]]]:
        """Return (attr_name, field_id, upstream_field_ids) per export."""
        return _read_field_links(
            section, "export-field", "data-name", "connection-input"
        )


class ColumnFilterBuilder:
    """Generate the 'Allow Column Filter' sheet based on strict business rules."""

    def __init__(self, rows: list, include_invalid: bool = True):
        self.rows = rows
        self.include_invalid = include_invalid

    def write(self, wb) -> None:
        sheet = wb.create_sheet("Allow Column Filter")
        sheet.append(
            [
                "Data Source",
                "Keep Active?",
                "Import Attributes",
                "Reason",
                "Merged Columns",
            ]
        )

        header_font = Font(color="FFFFFF", bold=True)
        header_fill = PatternFill(
            start_color="1F4E78", end_color="1F4E78", fill_type="solid"
        )
        red_font = Font(color="FF0000")
        missing_fill = PatternFill(
            start_color="FCE4EC", end_color="FCE4EC", fill_type="solid"
        )
        copy_fill = PatternFill(
            start_color="E3F2FD", end_color="E3F2FD", fill_type="solid"
        )
        pause_fill = PatternFill(
            start_color="FFE0B2", end_color="FFE0B2", fill_type="solid"
        )
        wrap_top_align = Alignment(wrap_text=True, vertical="top")

        all_sources = set()
        source_details = defaultdict(
            lambda: {
                "valid": defaultdict(set),
                "invalid": defaultdict(set),
                "is_missing": False,
            }
        )

        invalid_reason_text = "not connected to any export or no skip/blacklist/whitelist rules in intermediate stage"

        for row in self.rows:
            import_attr = str(row[0]) if len(row) > 0 and row[0] is not None else ""
            inter_rule = str(row[1]) if len(row) > 1 and row[1] is not None else ""
            export_attr = str(row[4]) if len(row) > 4 and row[4] is not None else ""
            note = str(row[5]) if len(row) > 5 and row[5] is not None else ""

            if not import_attr.strip() or import_attr == "[Column not defined]":
                continue

            has_export = (
                bool(export_attr.strip()) and export_attr != "[Column not defined]"
            )

            active_skip_rules = set()
            if inter_rule:
                for line_text in inter_rule.split("\n"):
                    if (
                        re.search(r"Skip|Whitelist|Blacklist", line_text, re.IGNORECASE)
                        and "Paused" not in line_text
                    ):
                        clean_rule = re.sub(r"^\d+\.", "", line_text.strip())
                        active_skip_rules.add(clean_rule)

            reasons = set()
            if has_export:
                reasons.add("Reaches Export")
            for rule in active_skip_rules:
                reasons.add(rule)

            is_valid = bool(reasons)

            if note in ("Missing Source", " "):
                names = ["Missing Source"]
            else:
                names = [part.strip() for part in note.split(";") if part.strip()]

            for name in names:
                all_sources.add(name)
                if name == "Missing Source":
                    source_details[name]["is_missing"] = True

                if is_valid:
                    for r in reasons:
                        source_details[name]["valid"][import_attr].add(r)
                    source_details[name]["invalid"].pop(import_attr, None)
                else:
                    if import_attr not in source_details[name]["valid"]:
                        source_details[name]["invalid"][import_attr].add(
                            invalid_reason_text
                        )

        for cell in sheet[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")

        def source_sort_key(s):
            is_yes = (not source_details[s]["is_missing"]) and bool(
                source_details[s]["valid"]
            )
            return (0 if is_yes else 1, s.lower())

        sorted_sources = sorted(all_sources, key=source_sort_key)

        # Phase 1: Write all YES rows (Global)
        written_sources = set()
        for source in sorted_sources:
            details = source_details[source]
            if details["is_missing"]:
                continue

            valid_attrs = sorted(details["valid"].keys())
            if not valid_attrs:
                continue

            merged_str = "\n".join(valid_attrs)
            first_row = True

            for attr in valid_attrs:
                reason_str = "\n".join(sorted(details["valid"][attr]))
                sheet.append(
                    [source, "Yes", attr, reason_str, merged_str if first_row else ""]
                )
                row_idx = sheet.max_row

                if merged_str and first_row:
                    cell = sheet.cell(row=row_idx, column=5)
                    cell.fill = copy_fill
                    cell.alignment = wrap_top_align
                    first_row = False
            written_sources.add(source)

        # Phase 2: Full output mode
        if self.include_invalid:
            for source in sorted_sources:
                details = source_details[source]
                is_missing = details["is_missing"]

                valid_attrs = (
                    [] if source in written_sources else sorted(details["valid"].keys())
                )
                invalid_attrs = sorted(details["invalid"].keys())

                merged_str = "\n".join(valid_attrs) if valid_attrs else ""
                first_row = True

                for attr in valid_attrs:
                    reason_str = "\n".join(sorted(details["valid"][attr]))
                    sheet.append(
                        [
                            source,
                            "No",
                            attr,
                            reason_str,
                            merged_str if first_row else "",
                        ]
                    )
                    row_idx = sheet.max_row

                    if merged_str and first_row:
                        cell = sheet.cell(row=row_idx, column=5)
                        cell.fill = copy_fill
                        cell.alignment = wrap_top_align
                        first_row = False

                    if is_missing:
                        for c in range(1, 6):
                            sheet.cell(row=row_idx, column=c).fill = missing_fill

                for attr in invalid_attrs:
                    reason_str = "\n".join(sorted(details["invalid"][attr]))
                    sheet.append([source, "No", attr, reason_str, ""])
                    row_idx = sheet.max_row
                    sheet.cell(row=row_idx, column=3).font = red_font
                    if is_missing:
                        for c in range(1, 6):
                            sheet.cell(row=row_idx, column=c).fill = missing_fill

        # Phase 3: Clean mode - append Pause List
        else:
            pause_sources = []
            for source in sorted_sources:
                details = source_details[source]
                is_yes = (not details["is_missing"]) and bool(details["valid"])
                if not is_yes:
                    pause_sources.append(source)

            if pause_sources:
                for source in pause_sources:
                    sheet.append([source, "No", "*(Pause this source)*", "", ""])
                    row_idx = sheet.max_row
                    for c in range(1, 6):
                        sheet.cell(row=row_idx, column=c).fill = pause_fill

        sheet.column_dimensions["A"].width = 45
        sheet.column_dimensions["B"].width = 15
        sheet.column_dimensions["C"].width = 40
        sheet.column_dimensions["D"].width = 55
        sheet.column_dimensions["E"].width = 60
        sheet.freeze_panes = "A2"


class AttrInvestigator:
    """Can automatically extract attributes in import, intermediate and
    export from a single slimedit page HTML.
    """

    def __init__(self):
        self.import_parser = ImportParser()
        self.inter_parser = IntermediateParser()
        self.export_parser = ExportParser()

        self.page_file_name = ""
        self.report_file_name = ""
        self.has_export = False

        self.import_section = ""
        self.inter_section = ""
        self.export_section = ""
        self.complete_attrs = []

        self.sheet_header_4 = [
            "Import",
            "Rule",
            "Intermediate",
            "Data Source",
        ]
        self.sheet_header_6 = [
            "Import",
            "Rule",
            "Intermediate",
            "Export Rule",
            "Export",
            "Data Source",
        ]

        self.purple_fill = PatternFill(
            start_color="7030A0",
            end_color="7030A0",
            fill_type="solid",
        )
        self.green_fill = PatternFill(
            start_color="92D050",
            end_color="92D050",
            fill_type="solid",
        )
        self.blue_fill = PatternFill(
            start_color="00B0F0",
            end_color="00B0F0",
            fill_type="solid",
        )
        self.font_color = Font(
            color="FFFFFF",
        )

    @staticmethod
    def sanitize_file_name(file_name: str) -> str:
        """Return a safe file name without an extension."""
        file_name = unescape(file_name)

        file_name = re.sub(
            r'[<>:"/\\|?*\x00-\x1f]',
            "_",
            file_name,
        )

        file_name = re.sub(
            r"\s+",
            " ",
            file_name,
        ).strip()

        file_name = file_name.rstrip(". ")

        file_name = re.sub(
            r"\.(xlsx|xls|txt|html?)$",
            "",
            file_name,
            flags=re.IGNORECASE,
        ).strip()

        return file_name[:180]

    def extract_report_file_name(self, html: str) -> str:
        """Extract the report name from the export stage header.

        Raw HTML is checked first. If no matching header is found, the HTML
        is decoded and checked again to support entity-escaped HTML.
        """

        def extract_from_content(content: str) -> str:
            th_pattern = r"<th\b[^>]*>"

            for match in re.finditer(
                th_pattern,
                content,
                flags=re.IGNORECASE | re.DOTALL,
            ):
                opening_tag = match.group(0)

                class_match = re.search(
                    r'\bclass\s*=\s*(["\'])(.*?)\1',
                    opening_tag,
                    flags=re.IGNORECASE | re.DOTALL,
                )

                if not class_match:
                    continue

                class_names = class_match.group(2).split()

                if "export-th" not in class_names or "stage-name-th" not in class_names:
                    continue

                title_match = re.search(
                    r'\btitle\s*=\s*(["\'])(.*?)\1',
                    opening_tag,
                    flags=re.IGNORECASE | re.DOTALL,
                )

                if not title_match:
                    continue

                file_name = self.sanitize_file_name(title_match.group(2))

                if file_name:
                    return file_name

            return ""

        # First try the original HTML.
        file_name = extract_from_content(html)

        if file_name:
            return file_name

        # Fall back to decoded HTML for content containing &lt;th ... &gt;.
        decoded_html = unescape(html)

        if decoded_html != html:
            return extract_from_content(decoded_html)

        return ""

    def get_cur_dir(self):
        """List candidate text files and let the user pick one."""
        text_files = [txt for txt in os.listdir() if txt.endswith(".txt")]

        if not text_files:
            raise FileNotFoundError("No .txt file found in the current directory.")

        for index, text_file in enumerate(text_files):
            print(f"{index+1} => {text_file}")

        active = True

        while active:
            try:
                user_input = input(
                    "Type the number of the slimedit page " "you want to process> "
                )

                index = int(user_input.strip()) - 1

                if index < 0 or index >= len(text_files):
                    print("Please type a number within the list above")
                    continue

                self.page_file_name = text_files[index]
                active = False

                print(f"You have selected: {self.page_file_name}")

            except ValueError:
                print("Please type a number!")

    def load_page(self):
        """Read the HTML file and split it into the three sections."""
        html = Path(self.page_file_name).read_text(encoding="utf-8")

        # Prioritize and sanitize the user-selected TXT file name.
        selected_file_name = Path(self.page_file_name).stem
        report_name = self.sanitize_file_name(selected_file_name)

        # Fall back to the file name extracted from the HTML.
        if not report_name:
            report_name = self.extract_report_file_name(html)

        if report_name:
            timestamp = datetime.now().strftime("%Y%m%d%H%M")
            self.report_file_name = f"{report_name}_{timestamp}_mapping"
        else:
            self.report_file_name = ""

        splitter = PageSplitter()
        (
            self.import_section,
            self.inter_section,
            self.export_section,
            self.has_export,
        ) = splitter.split(html)

    def merge_all(self) -> list:
        """Combine import, intermediate and (optional) export into rows.

        Each import -> intermediate -> export chain becomes one row.
        Intermediate entries without a downstream export keep their row
        with the export columns blank. Export entries without an upstream
        intermediate are appended with the earlier columns blank.

        Matching rules:
          import.connection[] contains intermediate.field
          export.connection[] contains intermediate.field
        """
        import_data = self.import_parser.read(self.import_section)
        inter_data = self.inter_parser.read(self.inter_section)
        export_data = (
            self.export_parser.read(self.export_section) if self.has_export else []
        )

        processed_inter = []

        for attr, field, conn, rules, paused in inter_data:
            if rules and paused:
                rules = apply_paused(
                    rules,
                    paused,
                )

            processed_inter.append(
                (
                    attr,
                    field,
                    conn,
                    rules,
                )
            )

        processed_export = []

        for attr, field, conn, rules, paused in export_data:
            if rules and paused:
                rules = apply_paused(
                    rules,
                    paused,
                )

            processed_export.append(
                (
                    attr,
                    field,
                    conn,
                    rules,
                )
            )

        rows = []
        used_inter_attrs = set()
        used_export_attrs = set()

        for import_attr, import_conn in import_data:
            import_conn_set = set(import_conn.split(" & "))

            matched_inter = [
                entry for entry in processed_inter if entry[1] in import_conn_set
            ]

            if not matched_inter:
                rows.append(
                    [
                        import_attr,
                        " ",
                        " ",
                        " ",
                        " ",
                        " ",
                    ]
                    if self.has_export
                    else [
                        import_attr,
                        " ",
                        " ",
                        " ",
                    ]
                )
                continue

            for (
                inter_attr,
                inter_field,
                inter_conn,
                inter_rules,
            ) in matched_inter:
                used_inter_attrs.add(inter_attr)

                matched_export = [
                    entry
                    for entry in processed_export
                    if (
                        entry[2]
                        and inter_field
                        and inter_field != " "
                        and inter_field in entry[2].split(" & ")
                    )
                ]

                if not matched_export:
                    rows.append(
                        [
                            import_attr,
                            inter_rules,
                            inter_attr,
                            " ",
                            " ",
                            " ",
                        ]
                        if self.has_export
                        else [
                            import_attr,
                            inter_rules,
                            inter_attr,
                            " ",
                        ]
                    )
                    continue

                for (
                    exp_attr,
                    exp_field,
                    exp_conn,
                    exp_rules,
                ) in matched_export:
                    used_export_attrs.add(exp_attr)

                    rows.append(
                        [
                            import_attr,
                            inter_rules,
                            inter_attr,
                            exp_rules,
                            exp_attr,
                            " ",
                        ]
                        if self.has_export
                        else [
                            import_attr,
                            inter_rules,
                            inter_attr,
                            " ",
                        ]
                    )

        for attr, field, conn, rules in processed_inter:
            if attr in used_inter_attrs:
                continue

            matched_export = [
                entry
                for entry in processed_export
                if (
                    entry[2]
                    and field
                    and field != " "
                    and field in entry[2].split(" & ")
                )
            ]

            if not matched_export:
                rows.append(
                    [
                        " ",
                        " ",
                        attr,
                        " ",
                        " ",
                        " ",
                    ]
                    if self.has_export
                    else [
                        " ",
                        " ",
                        attr,
                        " ",
                    ]
                )
                continue

            for (
                exp_attr,
                exp_field,
                exp_conn,
                exp_rules,
            ) in matched_export:
                used_export_attrs.add(exp_attr)

                rows.append(
                    [
                        " ",
                        " ",
                        attr,
                        exp_rules,
                        exp_attr,
                        " ",
                    ]
                    if self.has_export
                    else [
                        " ",
                        " ",
                        attr,
                        " ",
                    ]
                )

        if self.has_export:
            for attr, field, conn, rules in processed_export:
                if attr in used_export_attrs:
                    continue

                rows.append(
                    [
                        " ",
                        " ",
                        " ",
                        rules,
                        attr,
                        " ",
                    ]
                )

        return rows

    def filter_source(self):
        """Assign Main/Additional/Missing source notes to each import row."""
        additional = self.import_parser.read_additional(self.import_section)
        missing = self.import_parser.read_missing(self.import_section)

        for row in self.complete_attrs:
            import_name = row[0]

            if import_name == " ":
                continue

            source = None

            for attr, note in additional:
                if attr == import_name:
                    source = note
                    break

            if source is None:
                source = "Missing Source" if import_name in missing else "Main Source"

            row[-1] = source

    @staticmethod
    def _decode_entities(text: str) -> str:
        """Decode entity-encoded names (raw HTML encodes spaces / accents)."""
        if "&" not in text:
            return text
        for _ in range(3):
            decoded = unescape(text)
            if decoded == text:
                break
            text = decoded
        return text

    def clear_data(self):
        """Clear the nonsense html character in the import and intermediate"""
        for complete_attr in self.complete_attrs:
            complete_attr[0] = self._decode_entities(complete_attr[0])
            complete_attr[2] = self._decode_entities(complete_attr[2])

            if self.has_export:
                complete_attr[4] = self._decode_entities(complete_attr[4])

            if len(complete_attr) >= 4:
                note = complete_attr[-1]
                if "&" in note:
                    for _ in range(3):
                        decoded = unescape(note)
                        if decoded == note:
                            break
                        note = decoded
                    note = note.replace(
                        "<br/>Additional - ", ";"
                    ).replace("&lt;br/&gt;Additional - ", ";")
                complete_attr[-1] = note

    def save_file(self):
        """Save the complete attributes to an Excel file with the format
        defined in format_excel.
        """
        wb = Workbook()
        sheet = wb.active
        sheet.title = "all_attrs_inter_export"

        sheet.append(self.sheet_header_6 if self.has_export else self.sheet_header_4)

        for row in self.complete_attrs:
            cleaned_row = [None if str(val).strip() == "" else val for val in row]
            sheet.append(cleaned_row)

        self.format_excel(sheet)

        # create "Allow Column Filter" Sheet

        if self.has_export:
            ColumnFilterBuilder(self.complete_attrs, include_invalid=False).write(wb)

        if self.report_file_name:
            saved_file_name = f"{self.report_file_name}.xlsx"
        else:
            date_now = datetime.now().strftime("%Y_%m_%d_%H_%m_%S")
            saved_file_name = f"import_intermediate_attribute_" f"{date_now}.xlsx"

        wb.save(saved_file_name)

        print(f"Your file has been saved as {saved_file_name}")

    def format_excel(self, sheet):
        """Highlighting the unused attributes"""
        if self.has_export:
            main_columns = [
                "A",
                "B",
                "C",
                "D",
                "E",
                "F",
            ]
            headers = [
                "A1",
                "C1",
                "E1",
            ]
        else:
            main_columns = [
                "A",
                "B",
                "C",
                "D",
            ]
            headers = [
                "A1",
                "C1",
            ]

        for header in headers:
            sheet[f"{header}"].font = Font(
                color="FFFFFF",
                bold=True,
            )

        sheet["A1"].fill = self.green_fill
        sheet["C1"].fill = self.blue_fill

        if self.has_export:
            sheet["E1"].fill = self.green_fill

        for column in main_columns:
            sheet.column_dimensions[f"{column}"].width = 36

            sheet[f"{column}1"].alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

        for index, values in enumerate(
            self.complete_attrs,
            start=2,
        ):
            sheet[f"A{index}"].alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

            sheet[f"C{index}"].alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

            if self.has_export:
                sheet[f"E{index}"].alignment = Alignment(
                    horizontal="center",
                    vertical="center",
                )
                last_col = "F"
            else:
                last_col = "D"

            sheet[f"{last_col}{index}"].alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

            if values[0] == " " and values[2] != " ":
                sheet[f"C{index}"].fill = self.purple_fill
                sheet[f"C{index}"].font = self.font_color

            if values[0] != " " and values[2] == " ":
                sheet[f"A{index}"].fill = self.purple_fill
                sheet[f"A{index}"].font = self.font_color

    def start_process(self) -> None:
        """Starting to read html file and processing data"""
        start = time.time()

        self.get_cur_dir()
        self.load_page()

        self.complete_attrs = self.merge_all()

        self.filter_source()
        self.clear_data()

        end = time.time()

        print(f"Total processing time: " f"{round(end-start, 2)}s")

        return None


if __name__ == "__main__":
    attr_inves = AttrInvestigator()
    attr_inves.start_process()
    attr_inves.save_file()
