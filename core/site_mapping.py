"""
Site-level "Site Rule Mapping Only" report writer.

Produces one workbook per site (``reports/{project}/{site}/``):

* first sheet (``{site_name}``): seven columns
  ``feed name | link | Export attribute | rules | Intermediate attribute |
  rules | Import attribute`` with one row per retained main connection chain
  (Export -> Main/Warning Intermediate -> Main/Warning Import);
* optional ``Rulebox Lists`` sheet(s): one column per unique list reference
  (``List Ref L-...``) whose cells hold the full values; lists are stored
  once per site regardless of how many ruleboxes reference them.

The normal per-channel report path in :mod:`core.reporter` is untouched;
this module is only used when ``PipelineOptions.site_rule_mapping_only`` is
True.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import reporter
from .connections import (
    PLACEHOLDER,
    STAGE_EXPORT,
    STAGE_INTERMEDIATE,
    STATUS_MAIN,
    STATUS_WARNING,
)
from .models import CANCELLED_ERROR, ChannelResult

NOT_MAPPED_TEXT = "NOT MAPPED"
NO_RULES_TEXT = "/"

SITE_MAPPING_HEADERS = (
    "feed name",
    "link",
    "Export attribute",
    "rules",
    "Intermediate attribute",
    "rules",
    "Import attribute",
)

# Excel hard sheet limits (rows include the header row).
XLSX_MAX_COLUMNS = 16_384
XLSX_MAX_ROWS = 1_048_576
MAX_LIST_DATA_ROWS = XLSX_MAX_ROWS - 1

_VALID_STATUSES = frozenset({STATUS_MAIN, STATUS_WARNING})

# Reference-sheet styling (warm orange/green header fills, no borders).
_COLUMN_WIDTHS = (30.88, 36.0, 15.62, 43.88, 20.62, 25.62, 15.62)
_HEADER_ROW_HEIGHT = 55.5
_MIN_ROW_HEIGHT = 18.0
_MAX_ROW_HEIGHT = 409.0
_LINE_HEIGHT = 15.0
_ROW_PADDING = 3.0
_LIST_COLUMN_WIDTH = 60.0

_HEADER_FONT = Font(name="等线", size=11, bold=True)
_HEADER_ATTR_FONT = Font(
    name="Segoe UI", size=11, bold=True, color="FF2F4255"
)
_DATA_FONT = Font(name="等线", size=11)
_DATA_BOLD_FONT = Font(name="等线", size=11, bold=True)
_DATA_NO_RULES_FONT = Font(
    name="等线", size=11, bold=True, color="FFFF0000"
)
_ATTR_HEADER_FILL = PatternFill(
    fill_type="solid", start_color="FBE3D6", end_color="FBE3D6"
)
_RULES_HEADER_FILL = PatternFill(
    fill_type="solid", start_color="C2F1C8", end_color="C2F1C8"
)
_ALIGN_HEADER = Alignment(vertical="center")
_ALIGN_HEADER_CENTER = Alignment(horizontal="center", vertical="center")
_ALIGN_DATA = Alignment(vertical="center")
_ALIGN_CENTER = Alignment(horizontal="center", vertical="center")
_ALIGN_RULES = Alignment(
    horizontal="center", vertical="center", wrap_text=True
)

_LIST_HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
_LIST_HEADER_FILL = PatternFill(
    fill_type="solid", start_color="1F4E78", end_color="1F4E78"
)
_LIST_HEADER_ALIGN = Alignment(
    horizontal="center", vertical="center", wrap_text=True
)


@dataclass(frozen=True)
class MappingChain:
    """One retained main connection chain (Export <- Intermediate <- Import)."""

    export_attr: str
    intermediate_attr: str
    import_attr: str


@dataclass
class _ListColumn:
    header: str
    ref: str
    values: list[str]


@dataclass
class _ListSheetPlan:
    title: str
    columns: list[_ListColumn]


def _prop_key(name: str) -> str:
    return str(name or "").strip().lower()


def _attr_matcher(
    attrs: Iterable[str] | None, match: str
) -> Callable[[str], bool] | None:
    """Same matching semantics as core.rulebox (Exact / Broad)."""
    tokens = [
        str(attr).strip() for attr in (attrs or ()) if str(attr).strip()
    ]
    if not tokens:
        return None
    if (match or "exact").strip().lower() == "broad":
        folded = tuple(token.casefold() for token in tokens)
        return lambda name: any(t in str(name).casefold() for t in folded)
    allowed = {token.casefold() for token in tokens}
    return lambda name: str(name).strip().casefold() in allowed


def _status_rank(status: str) -> int:
    return 0 if status == STATUS_MAIN else 1


def _connection_index(conn_map) -> tuple[dict, dict]:
    """Best Main/Warning edge per export and per intermediate (casefolded)."""
    export_best: dict[str, tuple[str, str]] = {}
    for (inter, export), status in conn_map.export_links.items():
        if status not in _VALID_STATUSES:
            continue
        key = (export or "").strip().casefold()
        if not key:
            continue
        current = export_best.get(key)
        if current is None or _status_rank(status) < _status_rank(current[1]):
            export_best[key] = ((inter or "").strip(), status)

    import_best: dict[str, tuple[str, str]] = {}
    for (imp, inter), status in conn_map.import_links.items():
        if status not in _VALID_STATUSES:
            continue
        key = (inter or "").strip().casefold()
        if not key:
            continue
        current = import_best.get(key)
        if current is None or _status_rank(status) < _status_rank(current[1]):
            import_best[key] = ((imp or "").strip(), status)
    return export_best, import_best


def build_chains(
    result: ChannelResult,
    attrs: Iterable[str] | None = (),
    match: str = "exact",
) -> list[MappingChain]:
    """Retained main-chain rows for one channel, in row (export) order.

    Only chains that have an Export attribute and a Main/Warning
    Intermediate are kept; a missing Main/Warning Import becomes
    ``NOT MAPPED``. Sub/Twig/Error/none edges are ignored. When ``attrs``
    is non-empty a chain is kept when the Export or Intermediate attribute
    matches (Exact / Broad, case-insensitive).
    """
    conn_map = getattr(result, "connections", None)
    if conn_map is None:
        return []
    export_edges, import_edges = _connection_index(conn_map)
    if not export_edges:
        return []
    matcher = _attr_matcher(attrs, match)

    chains: list[MappingChain] = []
    seen_exports: set[str] = set()
    placeholder_key = PLACEHOLDER.casefold()
    for row in result.rows or ():
        if len(row) <= 4:
            continue
        raw_export = row[4]
        if raw_export is None:
            continue
        export_attr = str(raw_export).strip()
        if not export_attr or export_attr.casefold() == placeholder_key:
            continue
        key = export_attr.casefold()
        if key in seen_exports:
            continue
        seen_exports.add(key)

        export_edge = export_edges.get(key)
        if export_edge is None:
            continue
        inter_attr = export_edge[0]
        if not inter_attr:
            continue
        if matcher is not None and not (
            matcher(export_attr) or matcher(inter_attr)
        ):
            continue
        import_edge = import_edges.get(inter_attr.casefold())
        import_attr = import_edge[0] if import_edge is not None else ""
        if not import_attr:
            import_attr = NOT_MAPPED_TEXT
        chains.append(
            MappingChain(
                export_attr=export_attr,
                intermediate_attr=inter_attr,
                import_attr=import_attr,
            )
        )
    return chains


def _clean_attrs(attrs: Iterable[str] | None) -> list[str]:
    tokens: list[str] = []
    for attr in attrs or ():
        text = str(attr).strip()
        if text:
            tokens.append(text)
    return tokens


def no_rules_label(channel_name: str, attrs: Iterable[str] | None) -> str:
    """A-column text of a feed that has no retained rows."""
    tokens = _clean_attrs(attrs)[:10]
    if not tokens:
        return channel_name
    return f"{channel_name} - no related {', '.join(tokens)} rule(s)"


# ---------------------------------------------------------------------------
# Rulebox Lists (wide table)
# ---------------------------------------------------------------------------


def _next_sheet_title(base: str, used: set[str]) -> str:
    if base.casefold() not in used:
        return base
    index = 2
    while True:
        suffix = f" ({index})"
        trimmed = base[: max(1, reporter.SHEET_NAME_MAX_LEN - len(suffix))]
        candidate = f"{trimmed}{suffix}"
        if candidate.casefold() not in used:
            return candidate
        index += 1


def _plan_list_sheets(
    ref_values: dict[str, list[str]],
    base_title: str,
    *,
    used_titles: set[str] | None = None,
    max_columns: int = XLSX_MAX_COLUMNS,
    max_data_rows: int = MAX_LIST_DATA_ROWS,
) -> tuple[list[_ListSheetPlan], dict[str, str]]:
    """Pack one column per unique List Ref into wide sheets.

    A column holds up to ``max_data_rows`` values; extra values continue in
    another column of the same ref. A sheet holds up to ``max_columns``
    columns before a new ``... (2)`` sheet is started.
    """
    used = set(used_titles or ())
    plans: list[_ListSheetPlan] = []
    ref_sheet: dict[str, str] = {}
    current: _ListSheetPlan | None = None
    max_rows = max(1, int(max_data_rows))
    max_cols = max(1, int(max_columns))

    for ref, values in ref_values.items():
        chunks = [
            values[start : start + max_rows]
            for start in range(0, len(values), max_rows)
        ] or [[]]
        for part, chunk in enumerate(chunks, start=1):
            if current is None or len(current.columns) >= max_cols:
                title = _next_sheet_title(base_title, used)
                used.add(title.casefold())
                current = _ListSheetPlan(title=title, columns=[])
                plans.append(current)
            header = f"List Ref {ref}"
            if part > 1:
                header += f" ({part})"
            current.columns.append(
                _ListColumn(header=header, ref=ref, values=chunk)
            )
            if part == 1:
                ref_sheet[ref] = current.title
    return plans, ref_sheet


def _collect_site_list_refs(
    items: Sequence[tuple[ChannelResult, list[MappingChain]]],
    cfg: reporter._ListConfig,
) -> dict[str, list[str]]:
    """Ordered ``ref -> values`` for lists referenced by retained rules."""
    ref_values: dict[str, list[str]] = {}
    for result, chains in items:
        if not chains:
            continue
        groups = reporter._group_ruleboxes(result.ruleboxes)
        if not groups:
            continue
        used_keys: list[tuple[str, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        for chain in chains:
            for key in (
                (STAGE_EXPORT, _prop_key(chain.export_attr)),
                (STAGE_INTERMEDIATE, _prop_key(chain.intermediate_attr)),
            ):
                if key not in seen_keys:
                    seen_keys.add(key)
                    used_keys.append(key)
        for key in used_keys:
            for box in groups.get(key, ()):
                for param in getattr(box, "params", ()) or ():
                    name = str(getattr(param, "name", "") or "").strip()
                    label = str(getattr(param, "label", "") or "").strip()
                    text = reporter._normalize_param_value(
                        getattr(param, "value", "")
                    )
                    if not reporter._is_compact_list_param(
                        name or label, text, cfg
                    ):
                        continue
                    ref = reporter._list_ref(text)
                    if ref in ref_values:
                        continue
                    ref_values[ref] = reporter._list_param_values(text)
    return ref_values


def _safe_text_cell(sheet, value: str) -> object:
    """Write-only cell/value that keeps formula-looking text as text."""
    if value.startswith("="):
        cell = WriteOnlyCell(sheet, value=value)
        cell.data_type = "s"
        return cell
    return value


def _write_list_sheet(
    sheet,
    plan: _ListSheetPlan,
    stats: reporter._TruncationStats,
) -> None:
    """Write one wide ``List Ref`` column-per-ref sheet (write-only)."""
    ncols = len(plan.columns)
    if ncols == 0:
        return
    sheet.freeze_panes = "A2"
    for index in range(1, ncols + 1):
        sheet.column_dimensions[get_column_letter(index)].width = (
            _LIST_COLUMN_WIDTH
        )

    header_row = []
    for column in plan.columns:
        cell = WriteOnlyCell(sheet, value=column.header)
        cell.font = _LIST_HEADER_FONT
        cell.fill = _LIST_HEADER_FILL
        cell.alignment = _LIST_HEADER_ALIGN
        header_row.append(cell)
    sheet.append(header_row)

    clipped_values: list[list[str]] = []
    max_len = 0
    clip_limit = reporter._EXCEL_CELL_MAX
    illegal_re = reporter._ILLEGAL_XLSX_CHARS_RE
    for column in plan.columns:
        values: list[str] = []
        for raw in column.values:
            text = raw if isinstance(raw, str) else str(raw)
            if len(text) > clip_limit or illegal_re.search(text):
                text, omitted = reporter._clip_excel_text(text)
                if omitted:
                    stats.add(omitted, column.header)
            values.append(text)
        clipped_values.append(values)
        if len(values) > max_len:
            max_len = len(values)

    for row_index in range(max_len):
        row: list[object] = []
        for col_index in range(ncols):
            values = clipped_values[col_index]
            if row_index < len(values):
                row.append(_safe_text_cell(sheet, values[row_index]))
            else:
                row.append(None)
        while row and row[-1] is None:
            row.pop()
        if row:
            sheet.append(row)

    last_col = get_column_letter(ncols)
    sheet.auto_filter.ref = f"A1:{last_col}{max_len + 1}"


# ---------------------------------------------------------------------------
# Main sheet helpers
# ---------------------------------------------------------------------------


def _styled_cell(
    sheet,
    value,
    *,
    font: Font,
    alignment: Alignment,
    fill: PatternFill | None = None,
) -> WriteOnlyCell:
    cell = WriteOnlyCell(sheet, value=value)
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"
    cell.font = font
    cell.alignment = alignment
    if fill is not None:
        cell.fill = fill
    return cell


def _row_height(values: Sequence[object]) -> float:
    lines = 1
    for index in (0, 3, 5):
        value = values[index] if index < len(values) else None
        if isinstance(value, str) and value:
            width = max(1, int(_COLUMN_WIDTHS[index]))
            lines = max(lines, reporter._estimate_lines(value, width))
    return min(
        _MAX_ROW_HEIGHT,
        max(_MIN_ROW_HEIGHT, lines * _LINE_HEIGHT + _ROW_PADDING),
    )


def _write_site_workbook(
    out_path: Path,
    main_title: str,
    items: Sequence[tuple[ChannelResult, list[MappingChain]]],
    attrs: Sequence[str],
    cfg: reporter._ListConfig,
) -> reporter._TruncationStats:
    stats = reporter._TruncationStats()
    ref_values = _collect_site_list_refs(items, cfg)
    base_list_title = reporter._list_sheet_title(cfg)
    plans, ref_sheet = _plan_list_sheets(
        ref_values,
        base_list_title,
        used_titles={main_title.casefold()},
    )
    targets = reporter._ListTargets(column_sheets=ref_sheet)

    wb = Workbook(write_only=True)
    main = wb.create_sheet(main_title)
    main.freeze_panes = "A2"
    for index, width in enumerate(_COLUMN_WIDTHS, start=1):
        main.column_dimensions[get_column_letter(index)].width = width
    main.row_dimensions[1].height = _HEADER_ROW_HEIGHT

    header_row = []
    for index, text in enumerate(SITE_MAPPING_HEADERS, start=1):
        if index in (3, 5, 7):
            cell = _styled_cell(
                main,
                text,
                font=_HEADER_ATTR_FONT,
                alignment=_ALIGN_HEADER,
                fill=_ATTR_HEADER_FILL,
            )
        elif index in (4, 6):
            cell = _styled_cell(
                main,
                text,
                font=_HEADER_FONT,
                alignment=_ALIGN_HEADER_CENTER,
                fill=_RULES_HEADER_FILL,
            )
        else:
            cell = _styled_cell(
                main,
                text,
                font=_HEADER_FONT,
                alignment=_ALIGN_HEADER,
            )
        header_row.append(cell)
    main.append(header_row)

    sheet_row = 2
    for result, chains in items:
        sel = result.selection
        if not chains:
            label = no_rules_label(sel.channel_name, attrs)
            cell = _styled_cell(
                main,
                label,
                font=_DATA_NO_RULES_FONT,
                alignment=_ALIGN_DATA,
            )
            # Write-only sheets flush a row on append(), so the height
            # must be registered before the row is written.
            main.row_dimensions[sheet_row].height = _MIN_ROW_HEIGHT
            main.append([cell])
            sheet_row += 1
            continue

        ruleboxes = result.ruleboxes
        detail_map = reporter._rulebox_detail_map(
            ruleboxes, cfg=cfg, targets=targets
        ) if ruleboxes else {}
        title_map = reporter._rulebox_title_index(ruleboxes) if ruleboxes else {}
        feed_url = str(getattr(sel, "feed_url", "") or "").strip()
        start_row = sheet_row
        merge_feed = len(chains) > 1

        for index, chain in enumerate(chains):
            export_key = (STAGE_EXPORT, _prop_key(chain.export_attr))
            inter_key = (
                STAGE_INTERMEDIATE,
                _prop_key(chain.intermediate_attr),
            )
            export_detail = detail_map.get(export_key) or NO_RULES_TEXT
            inter_detail = detail_map.get(inter_key) or NO_RULES_TEXT
            export_detail, omitted = reporter._clip_excel_text(
                export_detail, title_index=title_map.get(export_key, ())
            )
            if omitted:
                stats.add(omitted, f"Export / {chain.export_attr}")
            inter_detail, omitted = reporter._clip_excel_text(
                inter_detail, title_index=title_map.get(inter_key, ())
            )
            if omitted:
                stats.add(omitted, f"Intermediate / {chain.intermediate_attr}")

            row_values: list[object] = [
                sel.channel_name if index == 0 else None,
                feed_url or None,
                chain.export_attr,
                export_detail,
                chain.intermediate_attr,
                inter_detail,
                chain.import_attr,
            ]
            row_cells: list[object] = []
            # Column A: feed name (only first row of a merged feed block).
            if index == 0:
                row_cells.append(
                    _styled_cell(
                        main,
                        sel.channel_name,
                        font=_DATA_BOLD_FONT,
                        alignment=_ALIGN_CENTER if merge_feed else _ALIGN_DATA,
                    )
                )
            else:
                row_cells.append(None)
            # Column B: feed destination link.
            if feed_url:
                row_cells.append(
                    _styled_cell(
                        main,
                        feed_url,
                        font=_DATA_FONT,
                        alignment=_ALIGN_DATA,
                    )
                )
            else:
                row_cells.append(None)
            # Column C: Export attribute.
            row_cells.append(
                _styled_cell(
                    main,
                    chain.export_attr,
                    font=_DATA_BOLD_FONT,
                    alignment=_ALIGN_DATA,
                )
            )
            # Column D: Export rules.
            row_cells.append(
                _styled_cell(
                    main,
                    export_detail,
                    font=_DATA_FONT,
                    alignment=_ALIGN_RULES,
                )
            )
            # Column E: Intermediate attribute.
            row_cells.append(
                _styled_cell(
                    main,
                    chain.intermediate_attr,
                    font=_DATA_BOLD_FONT,
                    alignment=_ALIGN_DATA,
                )
            )
            # Column F: Intermediate rules.
            row_cells.append(
                _styled_cell(
                    main,
                    inter_detail,
                    font=_DATA_FONT,
                    alignment=_ALIGN_RULES,
                )
            )
            # Column G: Import attribute.
            row_cells.append(
                _styled_cell(
                    main,
                    chain.import_attr,
                    font=_DATA_BOLD_FONT,
                    alignment=_ALIGN_DATA,
                )
            )
            # Register the height before append(): write-only rows are
            # streamed out immediately, later dimension edits are ignored.
            main.row_dimensions[sheet_row].height = _row_height(row_values)
            main.append(row_cells)
            sheet_row += 1

        if merge_feed:
            main.merged_cells.add(f"A{start_row}:A{sheet_row - 1}")

    main.auto_filter.ref = f"A1:G{sheet_row - 1}"

    for plan in plans:
        sheet = wb.create_sheet(plan.title)
        _write_list_sheet(sheet, plan, stats)

    try:
        wb.save(out_path)
    except OSError as exc:
        raise reporter.ReportError(f"cannot write {out_path}: {exc}") from exc
    return stats


def _emit_warnings(
    written: Sequence[tuple[Path, str, reporter._TruncationStats]],
    on_warning: Callable[[str], None] | None,
) -> None:
    messages: list[str] = []
    total_cells = 0
    max_omitted = 0
    for path, label, stats in written:
        if not stats.cells:
            continue
        total_cells += stats.cells
        max_omitted = max(max_omitted, stats.max_omitted)
        detail = f"max {stats.max_omitted:,} chars omitted"
        if stats.worst_label:
            detail += f" at {stats.worst_label}"
        messages.append(
            f"[WARN] Report {label} ({path.name}): {stats.cells} cell(s) "
            f"truncated at Excel's {reporter._EXCEL_CELL_MAX:,}-char limit "
            f"({detail})."
        )
    if total_cells:
        messages.append(
            f"[WARN] Report truncation summary: {total_cells} cell(s) "
            f"truncated at Excel's {reporter._EXCEL_CELL_MAX:,}-char limit "
            f"in site mapping report(s); max {max_omitted:,} chars omitted."
        )
    for message in messages:
        print(message)
        if on_warning is not None:
            try:
                on_warning(message)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Public entry point (called by core.reporter.write_reports)
# ---------------------------------------------------------------------------


def write_site_mapping_reports(
    results: list[ChannelResult],
    directory: Path | str,
    *,
    timestamp: str | None = None,
    attrs: Iterable[str] | None = (),
    attr_match: str = "exact",
    cfg: reporter._ListConfig | None = None,
    on_warning: Callable[[str], None] | None = None,
    on_progress: reporter.WriteProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> list[Path]:
    """Write one mapping workbook per site plus the shared errors workbook."""
    try:
        base_dir = directory if isinstance(directory, Path) else Path(directory)
    except TypeError as exc:
        raise reporter.ReportError(
            f"directory must be a str or Path, got {type(directory).__name__}"
        ) from exc
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise reporter.ReportError(
            f"cannot create output directory {base_dir}: {exc}"
        ) from exc

    if timestamp is None:
        timestamp = datetime.now().strftime(reporter.TIMESTAMP_FORMAT)
    cfg = cfg or reporter._list_config()
    tokens = _clean_attrs(attrs)
    attr_match = (attr_match or "exact").strip().lower()

    succeeded = [r for r in results if r.succeeded]
    failed = [r for r in results if r.error is not None and not r.cancelled]

    groups: dict[tuple[Path, str], list[ChannelResult]] = {}
    site_order: list[tuple[Path, str]] = []
    for result in succeeded:
        key = reporter._site_key_for(base_dir, result.selection)
        if key not in groups:
            groups[key] = []
            site_order.append(key)
        groups[key].append(result)

    written: list[Path] = []
    written_stats: list[tuple[Path, str, reporter._TruncationStats]] = []
    used_site_dirs: dict[Path, set[str]] = {}
    done = 0
    total = len(succeeded)

    for site_key in site_order:
        group = groups[site_key]
        if cancel_event is not None and cancel_event.is_set():
            for result in group:
                result.error = CANCELLED_ERROR
                done += 1
                reporter._notify_write_progress(
                    on_progress,
                    done,
                    total,
                    result.selection,
                    "cancelled",
                )
            continue

        project_dir = site_key[0]
        sel0 = group[0].selection
        raw_site = sel0.site_name or sel0.site_id or "unknown_site"
        safe_site = reporter._sanitize_filename(
            raw_site, sel0.site_id or "unknown_site"
        )
        safe_site = reporter._unique_site_dirname(
            safe_site,
            sel0.site_id,
            used_site_dirs.setdefault(project_dir, set()),
        )
        target_dir = project_dir / safe_site
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise reporter.ReportError(
                f"cannot create report directory {target_dir}: {exc}"
            ) from exc

        site_label = sel0.site_name or sel0.site_id or "Site"
        main_title = reporter._sanitize_sheet_name(
            sel0.site_name, sel0.site_id or "Site"
        )
        items = [
            (result, build_chains(result, tokens, attr_match))
            for result in group
        ]
        site_file_base = reporter._sanitize_filename(
            sel0.site_name, sel0.site_id or "site"
        )
        out_path = target_dir / f"{site_file_base}_ruleboxes_{timestamp}.xlsx"
        stats = _write_site_workbook(
            out_path, main_title, items, tokens, cfg
        )
        written.append(out_path)
        written_stats.append((out_path, site_label, stats))
        for result in group:
            done += 1
            reporter._notify_write_progress(
                on_progress,
                done,
                total,
                result.selection,
                "written",
            )

    if failed:
        reporter._write_errors_file(base_dir / reporter.ERRORS_FILENAME, failed)
    else:
        stale = base_dir / reporter.ERRORS_FILENAME
        try:
            if stale.exists():
                stale.unlink()
        except OSError:
            pass

    _emit_warnings(written_stats, on_warning)
    return written
