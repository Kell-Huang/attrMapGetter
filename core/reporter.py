from __future__ import annotations

import multiprocessing
import os
import re
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.styles.styleable import StyleArray
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from attInvestigator import ColumnFilterBuilder

from . import rulebox
from .connections import (
    STAGE_EXPORT,
    STAGE_INTERMEDIATE,
    STATUS_ERROR,
    STATUS_MAIN,
    STATUS_NONE,
    STATUS_SUB,
    STATUS_TWIG,
    STATUS_WARNING,
)
from .models import ChannelResult
from .settings import section

_report = section("report")

IMPORT_CONNECTION_HEADER = "Import Connection"
EXPORT_CONNECTION_HEADER = "Export Connection"

HEADER_6 = [
    "Import",
    IMPORT_CONNECTION_HEADER,
    "Rule",
    "Intermediate",
    EXPORT_CONNECTION_HEADER,
    "Export Rule",
    "Export",
    "Data Source",
]
HEADER_4 = [
    "Import",
    IMPORT_CONNECTION_HEADER,
    "Rule",
    "Intermediate",
    "Data Source",
]

MAX_COLUMNS = 8
COLUMN_WIDTH = 36
CONNECTION_COLUMN_WIDTH = 22
ROW_HEIGHT_DATA = 18
ROW_HEIGHT_HEADER = 22
ROW_HEIGHT_TITLE = 22
# Upper bound for automatic per-channel write workers (report.write_workers
# <= 0). Leaves a couple of cores free when a run saturates the machine.
MAX_AUTO_WRITE_WORKERS = 6

FILENAME_MAX_LEN = 200
SHEET_NAME_MAX_LEN = 31
TIMESTAMP_FORMAT = str(_report["timestamp_format"])

TITLE_FILL = PatternFill(start_color="1D1D1F", end_color="1D1D1F", fill_type="solid")
GREEN_FILL = PatternFill(start_color="92D050", end_color="92D050", fill_type="solid")
BLUE_FILL = PatternFill(start_color="00B0F0", end_color="00B0F0", fill_type="solid")
PURPLE_FILL = PatternFill(start_color="7030A0", end_color="7030A0", fill_type="solid")
ERROR_HEADER_FILL = PatternFill(
    start_color="FAFAFA", end_color="FAFAFA", fill_type="solid"
)

_HEADER_COLUMN_FILLS: dict[str, PatternFill] = {
    "Import": GREEN_FILL,
    "Intermediate": BLUE_FILL,
    "Export": GREEN_FILL,
}

# Connection status cell styles on the first sheet.
CONNECTION_SUB_FILL = PatternFill(
    start_color="E3F2FD", end_color="E3F2FD", fill_type="solid"
)
CONNECTION_WARNING_FILL = PatternFill(
    start_color="FFF2CC", end_color="FFF2CC", fill_type="solid"
)
CONNECTION_ERROR_FILL = PatternFill(
    start_color="FDE7E9", end_color="FDE7E9", fill_type="solid"
)
CONNECTION_WARNING_FONT = Font(color="7F6000", size=11)
CONNECTION_ERROR_FONT = Font(color="9C0006", size=11)

_CONNECTION_FILLS: dict[str, PatternFill] = {
    STATUS_SUB: CONNECTION_SUB_FILL,
    STATUS_WARNING: CONNECTION_WARNING_FILL,
    STATUS_ERROR: CONNECTION_ERROR_FILL,
}
_CONNECTION_FONTS: dict[str, Font] = {
    STATUS_WARNING: CONNECTION_WARNING_FONT,
    STATUS_ERROR: CONNECTION_ERROR_FONT,
}

TITLE_FONT = Font(color="FFFFFF", bold=True, size=11)
HEADER_WHITE_FONT = Font(color="FFFFFF", bold=True, size=11)
HEADER_DEFAULT_FONT = Font(color="1D1D1F", bold=True, size=11)
DATA_FONT = Font(color="1D1D1F", size=11)
DATA_WHITE_FONT = Font(color="FFFFFF", size=11)

BORDER_SIDE = Side(style="thin", color="D1D1D6")
CELL_BORDER = Border(
    left=BORDER_SIDE,
    right=BORDER_SIDE,
    top=BORDER_SIDE,
    bottom=BORDER_SIDE,
)

TITLE_ALIGN = Alignment(horizontal="left", vertical="center", wrap_text=False)
HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
DATA_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=False)

_INVALID_FILENAME_CHARS = str.maketrans({c: "_" for c in r':\/?*[]<>|"'})
_INVALID_SHEET_CHARS = str.maketrans({c: "_" for c in r":\/?*[]"})

ERRORS_FILENAME = str(_report["errors_filename"])

# Rulebox sheet -------------------------------------------------------------

RULEBOX_SHEET_NAME = str(_report["rulebox_sheet_name"])
RULEBOX_SUMMARY_PREFIX = str(_report["rulebox_summary_prefix"])
RULEBOX_HEADERS = [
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
]
_RULEBOX_WIDTHS = [7, 12, 26, 6, 32, 52, 64, 8, 14, 24, 32, 10, 9, 13]
_RULEBOX_WRAP_COLS = frozenset(
    {5, 6, 7}
)  # Rulebox Title, Description, Detailed Rulebox
_RULEBOX_SUMMARY_ID_HEADERS = [
    "Project",
    "Project ID",
    "Site",
    "Site ID",
    "Feed",
    "Channel ID",
]
RULEBOX_SUMMARY_HEADERS = _RULEBOX_SUMMARY_ID_HEADERS + RULEBOX_HEADERS
_RULEBOX_SUMMARY_WIDTHS = [24, 14, 24, 12, 28, 14] + _RULEBOX_WIDTHS
_RULEBOX_SUMMARY_WRAP_COLS = frozenset(
    col + len(_RULEBOX_SUMMARY_ID_HEADERS) for col in _RULEBOX_WRAP_COLS
)
_RULEBOX_TEXT_ALIGN = Alignment(horizontal="left", vertical="top", wrap_text=True)
_RULEBOX_HEADER_FILL = PatternFill(
    start_color="1F4E78", end_color="1F4E78", fill_type="solid"
)
_STAGE_LABELS = {"export": "Export", "intermediate": "Intermediate"}

# Excel hard limits: cell text max 32767 chars; control chars are illegal.
_EXCEL_CELL_MAX = 32767
_CLIP_MARKER_RESERVE = 60
_ILLEGAL_XLSX_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class ReportError(Exception):
    """Raised when a workbook cannot be written."""


class _StyleTable:
    """Reusable openpyxl style arrays for one workbook.

    Setting ``font`` / ``alignment`` / ``border`` on every cell goes through
    three style descriptors, re-hashes the shared style objects and stores
    three separate style ids per cell. Large report sheets have only a
    handful of distinct combinations, so build each ``StyleArray`` once and
    assign it directly to ``cell._style`` (openpyxl only reads that array
    afterwards and deduplicates it into the workbook's style list on save).
    """

    __slots__ = ("_workbook", "_cache")

    def __init__(self, workbook: Workbook) -> None:
        self._workbook = workbook
        self._cache: dict[tuple[int, int, int, int], StyleArray] = {}

    def array(
        self,
        *,
        font: Font | None = None,
        fill: PatternFill | None = None,
        border: Border | None = None,
        alignment: Alignment | None = None,
    ) -> StyleArray:
        key = (id(font), id(fill), id(border), id(alignment))
        style = self._cache.get(key)
        if style is None:
            wb = self._workbook
            font_id = wb._fonts.add(font) if font is not None else 0
            fill_id = wb._fills.add(fill) if fill is not None else 0
            border_id = wb._borders.add(border) if border is not None else 0
            align_id = wb._alignments.add(alignment) if alignment is not None else 0
            style = StyleArray(
                [font_id, fill_id, border_id, 0, 0, align_id, 0, 0, 0]
            )
            self._cache[key] = style
        return style


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def write_reports(
    results: list[ChannelResult],
    out_dir: Path | str,
    *,
    workers: int | None = None,
    group_by_site: bool | None = None,
) -> list[Path]:
    """Write one workbook per successful channel plus optional summary.

    ``group_by_site`` defaults to ``report.group_by_site`` from settings.
    True writes ``{out_dir}/{project}/{site}/``; False keeps
    ``{out_dir}/{project}/``. The Ruleboxes summary and ``_errors.xlsx``
    always stay at the root of ``out_dir``.
    """
    if group_by_site is None:
        group_by_site = bool(_report.get("group_by_site", True))
    try:
        directory = out_dir if isinstance(out_dir, Path) else Path(out_dir)
    except TypeError as exc:
        raise ReportError(
            f"out_dir must be a str or Path, got {type(out_dir).__name__}"
        ) from exc

    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ReportError(f"cannot create output directory {directory}: {exc}") from exc

    timestamp = datetime.now().strftime(TIMESTAMP_FORMAT)

    succeeded = [r for r in results if r.succeeded]
    failed = [r for r in results if r.error is not None]

    tasks: list[tuple[Path, ChannelResult]] = []
    used_filenames: dict[Path, set[str]] = {}
    used_site_dirs: dict[Path, set[str]] = {}
    site_dirs: dict[tuple[Path, str], Path] = {}

    for result in succeeded:
        sel = result.selection
        # Organize output files into subfolders by project, optionally by
        # site as well (one shared folder per site inside the project).
        raw_project = sel.project_name or "unknown_project"
        safe_project = _sanitize_filename(raw_project, "unknown_project")
        project_dir = directory / safe_project

        if group_by_site:
            site_key = (project_dir, sel.site_id or sel.site_name or "")
            target_dir = site_dirs.get(site_key)
            if target_dir is None:
                used_sites = used_site_dirs.setdefault(project_dir, set())
                raw_site = sel.site_name or sel.site_id or "unknown_site"
                safe_site = _sanitize_filename(
                    raw_site, sel.site_id or "unknown_site"
                )
                safe_site = _unique_site_dirname(
                    safe_site, sel.site_id, used_sites
                )
                target_dir = project_dir / safe_site
                site_dirs[site_key] = target_dir
        else:
            target_dir = project_dir

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ReportError(
                f"cannot create report directory {target_dir}: {exc}"
            ) from exc

        base = _sanitize_filename(sel.channel_name, sel.channel_id)
        unique = _unique_filename(
            base,
            sel.channel_id,
            used_filenames.setdefault(target_dir, set()),
        )

        out_path = target_dir / f"{unique}__{timestamp}.xlsx"
        tasks.append((out_path, result))

    _write_channel_reports(tasks, workers=workers)
    written: list[Path] = [out_path for out_path, _result in tasks]

    if failed:
        # _errors.xlsx remains at the root of the reports directory
        _write_errors_file(directory / ERRORS_FILENAME, failed)
    else:
        stale = directory / ERRORS_FILENAME
        try:
            if stale.exists():
                stale.unlink()
        except OSError:
            pass

    summary_path = _write_rulebox_summary(directory, succeeded, timestamp)
    if summary_path is not None:
        written.append(summary_path)

    return written


def _write_channel_reports(
    tasks: list[tuple[Path, ChannelResult]],
    *,
    workers: int | None = None,
) -> None:
    """Write per-channel workbooks, spread over worker processes.

    ``workers`` None reads ``report.write_workers``; 0 or less picks an
    automatic count (CPU count capped at ``MAX_AUTO_WRITE_WORKERS``); 1
    forces serial writes. Workbook building is CPU-bound (and holds the
    GIL), so a process pool is used instead of threads. Output order is
    already fixed by ``tasks``.
    """
    if not tasks:
        return
    count = _resolve_write_workers(workers, len(tasks))
    if count <= 1:
        for out_path, result in tasks:
            _write_single_channel(out_path, result)
        return

    # Spawn explicitly: the pipeline runs inside a Qt worker thread, and
    # forking a multithreaded process is unsafe (and spawn is the Windows
    # default anyway).
    context = multiprocessing.get_context("spawn")
    try:
        with ProcessPoolExecutor(
            max_workers=count, mp_context=context
        ) as executor:
            # Consume the iterator so worker exceptions propagate here.
            for _path in executor.map(_write_channel_task, tasks, chunksize=1):
                pass
    except ReportError:
        raise
    except Exception as exc:  # noqa: BLE001
        # The pool may be unavailable in embedded / interactive launchers,
        # or a child may fail for an environment reason; writing serially
        # still produces the reports (partially written files are
        # overwritten in place).
        print(
            "[WARN] parallel report writing failed "
            f"({type(exc).__name__}: {exc}); falling back to serial"
        )
        for out_path, result in tasks:
            _write_single_channel(out_path, result)


def _write_channel_task(task: tuple[Path, ChannelResult]) -> str:
    out_path, result = task
    _write_single_channel(out_path, result)
    return str(out_path)


def _resolve_write_workers(requested: int | None, task_count: int) -> int:
    if task_count <= 1:
        return 1
    if requested is None:
        raw = _report.get("write_workers", 0)
        try:
            requested = int(raw)
        except (TypeError, ValueError):
            requested = 0
    requested = int(requested)
    if requested <= 0:
        requested = min(
            os.cpu_count() or 1,
            MAX_AUTO_WRITE_WORKERS,
            task_count,
        )
    return max(1, min(requested, task_count))


# ---------------------------------------------------------------------------
# Single-channel workbook
# ---------------------------------------------------------------------------


def _write_single_channel(out_path: Path, result: ChannelResult) -> None:
    wb = Workbook()
    sheet = wb.active
    sheet.title = _sanitize_sheet_name(
        result.selection.channel_name,
        result.selection.channel_id,
    )
    _apply_column_widths(sheet, result.has_export)
    sheet.freeze_panes = "A3"

    _write_channel_block(sheet, 1, result)

    # Generate additional cleanup sheets if export data exists
    if result.has_export:
        try:
            ColumnFilterBuilder(result.rows, include_invalid=False).write(wb)

            # Append Site ID and Channel ID to "Allow Columns" sheet
            for sheet_name in ("Allow Columns", "Allow Column Filter"):
                if sheet_name not in wb.sheetnames:
                    continue
                allow_sheet = wb[sheet_name]
                last_col_idx = allow_sheet.max_column + 1

                header_font = Font(color="FFFFFF", bold=True)
                header_fill = PatternFill(
                    start_color="1F4E78", end_color="1F4E78", fill_type="solid"
                )
                wrap_align = Alignment(vertical="center", wrap_text=True)

                cell_site = allow_sheet.cell(
                    row=1, column=last_col_idx, value="Site ID"
                )
                cell_chan = allow_sheet.cell(
                    row=1, column=last_col_idx + 1, value="Channel ID"
                )

                for cell in (cell_site, cell_chan):
                    cell.font = header_font
                    cell.fill = header_fill
                    cell.alignment = wrap_align

                allow_sheet.cell(
                    row=2, column=last_col_idx, value=result.selection.site_id
                ).alignment = wrap_align
                allow_sheet.cell(
                    row=2, column=last_col_idx + 1, value=result.selection.channel_id
                ).alignment = wrap_align

                allow_sheet.column_dimensions[get_column_letter(last_col_idx)].width = (
                    15
                )
                allow_sheet.column_dimensions[
                    get_column_letter(last_col_idx + 1)
                ].width = 15

        except Exception as e:
            print(f"[WARN] Failed to generate cleanup sheets: {e}")

    ruleboxes = getattr(result, "ruleboxes", None)
    if ruleboxes:
        try:
            _write_ruleboxes_sheet(wb, result, ruleboxes)
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] Failed to generate rulebox sheet: {e}")

    try:
        wb.save(out_path)
    except OSError as exc:
        raise ReportError(f"cannot write {out_path}: {exc}") from exc


_TITLE_SMALL_WORDS = frozenset(
    {
        "a", "an", "and", "as", "at", "but", "by", "for", "if", "in",
        "into", "of", "on", "or", "the", "to", "via", "vs", "with",
    }
)


def _title_case(text: str) -> str:
    """Fallback Title Case for old caches without display_title."""
    tokens: list[str] = []
    for wi, word in enumerate(str(text or "").strip().split()):
        parts: list[str] = []
        for pi, part in enumerate(word.split("/")):
            if not part:
                parts.append(part)
                continue
            core = part.strip("()[]")
            if (pi > 0 or wi > 0) and core.lower() in _TITLE_SMALL_WORDS:
                parts.append(part.lower())
            else:
                parts.append(part[0].upper() + part[1:])
        tokens.append("/".join(parts))
    return " ".join(tokens)


def _rulebox_title(box) -> str:
    display = str(getattr(box, "display_title", "") or "").strip()
    if display:
        return display
    return _title_case(str(getattr(box, "title", "") or ""))


def _format_rulebox_params(box) -> str:
    """Render parameters like the frontend card: one `Label: value` per line."""
    lines: list[str] = []
    for param in getattr(box, "params", ()) or ():
        label = str(getattr(param, "label", "") or "").strip()
        name = str(getattr(param, "name", "") or "").strip()
        key = label or name or "param"
        raw_value = str(getattr(param, "value", "") or "")
        value = raw_value.replace("\r\n", "\n").replace("\r", "\n")
        if not value.strip():
            lines.append(f"{key}: (empty)")
        elif "\n" in value:
            lines.append(f"{key}:\n{value.strip(chr(10))}")
        else:
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def _estimate_lines(text: str, width: int) -> int:
    if not text:
        return 1
    width = max(1, width)
    return sum(
        max(1, -(-len(line) // width)) for line in str(text).split("\n")
    )


def _rulebox_detailed(box) -> str:
    """Rulebox title followed by its parameter lines in one report cell."""
    title_text = _rulebox_title(box)
    params_text = _format_rulebox_params(box)
    return "\n".join(part for part in (title_text, params_text) if part)


def _rulebox_display(box) -> tuple[str, str, str]:
    """Return (title, description, detailed rulebox) for report columns."""
    title_text = _rulebox_title(box)
    description = str(getattr(box, "description", "") or "")
    detailed_text = _rulebox_detailed(box)
    return title_text, description, detailed_text


def _rulebox_values(
    box,
    row_ref,
    title_text: str,
    description: str,
    detailed_text: str,
) -> list:
    stage = str(getattr(box, "stage", "") or "")
    attr = str(getattr(box, "attribute", "") or "")
    return [
        row_ref,
        _STAGE_LABELS.get(stage, stage),
        attr,
        getattr(box, "order", ""),
        title_text,
        description,
        detailed_text,
        "Paused" if getattr(box, "paused", False) else "Active",
        ", ".join(getattr(box, "segments", ()) or ()) or "All",
        getattr(box, "schedule", ""),
        ", ".join(getattr(box, "tags", ()) or ()),
        ", ".join(getattr(box, "groups", ()) or ()),
        getattr(box, "box_id", ""),
        getattr(box, "pid", ""),
    ]


def _rulebox_row_height(title_text: str, description: str, detailed_text: str) -> float:
    wrapped = max(
        _estimate_lines(title_text, 30),
        _estimate_lines(description, 50),
        _estimate_lines(detailed_text, 62),
    )
    return min(409, max(ROW_HEIGHT_DATA, 14.5 * wrapped + 4))


def _write_rulebox_header(
    sheet: Worksheet,
    headers: list[str],
    style_table: _StyleTable | None = None,
) -> None:
    table = style_table or _StyleTable(sheet.parent)
    style = table.array(
        font=HEADER_WHITE_FONT,
        fill=_RULEBOX_HEADER_FILL,
        border=CELL_BORDER,
        alignment=HEADER_ALIGN,
    )
    for col, text in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col, value=text)
        cell._style = style
    sheet.row_dimensions[1].height = ROW_HEIGHT_HEADER


def _write_ruleboxes_sheet(wb: Workbook, result: ChannelResult, ruleboxes) -> None:
    """Append a Ruleboxes sheet: one row per applied rulebox card."""
    title = _unique_sheet_name(wb, RULEBOX_SHEET_NAME)
    sheet = wb.create_sheet(title)
    sheet.freeze_panes = "A2"

    table = _StyleTable(wb)
    _write_rulebox_header(sheet, RULEBOX_HEADERS, table)
    for i, width in enumerate(_RULEBOX_WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width

    positions = rulebox.row_position_map(result.rows)
    row = 2
    for box in ruleboxes:
        stage = str(getattr(box, "stage", "") or "")
        attr = str(getattr(box, "attribute", "") or "")
        pos = positions.get((stage, attr.lower()))
        # Main sheet: row 1 title, row 2 header, data starts at row 3.
        row_ref = pos + 3 if pos is not None else ""
        title_text, description, detailed_text = _rulebox_display(box)
        values = _rulebox_values(
            box, row_ref, title_text, description, detailed_text
        )
        _write_rulebox_row(sheet, row, values, style_table=table)
        sheet.row_dimensions[row].height = _rulebox_row_height(
            title_text, description, detailed_text
        )
        row += 1

    if row > 2:
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(RULEBOX_HEADERS))}{row - 1}"
        )


def _write_rulebox_summary(
    directory: Path, results: list[ChannelResult], timestamp: str
) -> Path | None:
    """Write one flat Ruleboxes sheet across channels; None when no boxes.

    Uses openpyxl's write-only workbook so rows stream to disk instead of
    the whole cross-channel sheet (tens of thousands of rows, 20 columns)
    being built in memory first.
    """
    entries: list[tuple[ChannelResult, dict, list]] = []
    total = 0
    for result in results:
        if not result.succeeded:
            continue
        boxes = list(getattr(result, "ruleboxes", None) or ())
        if not boxes:
            continue
        entries.append(
            (result, rulebox.row_position_map(result.rows), boxes)
        )
        total += len(boxes)
    if not total:
        return None

    wb = Workbook(write_only=True)
    sheet = wb.create_sheet(RULEBOX_SHEET_NAME)
    sheet.freeze_panes = "A2"
    for i, width in enumerate(_RULEBOX_SUMMARY_WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width

    table = _StyleTable(wb)
    header_style = table.array(
        font=HEADER_WHITE_FONT,
        fill=_RULEBOX_HEADER_FILL,
        border=CELL_BORDER,
        alignment=HEADER_ALIGN,
    )
    header_cells = []
    for text in RULEBOX_SUMMARY_HEADERS:
        cell = WriteOnlyCell(sheet, value=text)
        cell._style = header_style
        header_cells.append(cell)
    sheet.row_dimensions[1].height = ROW_HEIGHT_HEADER
    sheet.append(header_cells)

    plain_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=DATA_ALIGN
    )
    wrap_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=_RULEBOX_TEXT_ALIGN
    )

    row = 2
    for result, positions, boxes in entries:
        sel = result.selection
        ident = [
            sel.project_name,
            sel.project_id,
            sel.site_name,
            sel.site_id,
            sel.channel_name,
            sel.channel_id,
        ]
        for box in boxes:
            stage = str(getattr(box, "stage", "") or "")
            attr = str(getattr(box, "attribute", "") or "")
            pos = positions.get((stage, attr.lower()))
            row_ref = pos + 3 if pos is not None else ""
            title_text, description, detailed_text = _rulebox_display(box)
            values = ident + _rulebox_values(
                box, row_ref, title_text, description, detailed_text
            )
            cells = []
            for col, value in enumerate(values, start=1):
                cell = WriteOnlyCell(sheet, value=_excel_safe(value))
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    # Keep text values as text, never as formulas.
                    cell.data_type = "s"
                cell._style = (
                    wrap_style
                    if col in _RULEBOX_SUMMARY_WRAP_COLS
                    else plain_style
                )
                cells.append(cell)
            # Row dimensions must be set before the row is streamed out.
            sheet.row_dimensions[row].height = _rulebox_row_height(
                title_text, description, detailed_text
            )
            sheet.append(cells)
            row += 1

    sheet.auto_filter.ref = (
        f"A1:{get_column_letter(len(RULEBOX_SUMMARY_HEADERS))}{row - 1}"
    )
    prefix = _sanitize_filename(RULEBOX_SUMMARY_PREFIX, "Ruleboxes_summary")
    out_path = directory / f"{prefix}__{timestamp}.xlsx"
    try:
        wb.save(out_path)
    except OSError as exc:
        raise ReportError(f"cannot write {out_path}: {exc}") from exc
    return out_path


def _write_rulebox_row(
    sheet: Worksheet,
    row: int,
    values: list,
    wrap_cols: frozenset[int] = _RULEBOX_WRAP_COLS,
    style_table: _StyleTable | None = None,
) -> None:
    table = style_table or _StyleTable(sheet.parent)
    plain_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=DATA_ALIGN
    )
    wrap_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=_RULEBOX_TEXT_ALIGN
    )
    for col, value in enumerate(values, start=1):
        cell = sheet.cell(row=row, column=col, value=_excel_safe(value))
        if isinstance(cell.value, str) and cell.value.startswith("="):
            # Keep text values as text, never as formulas.
            cell.data_type = "s"
        cell._style = wrap_style if col in wrap_cols else plain_style


def _excel_safe(value) -> object:
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    text = _ILLEGAL_XLSX_CHARS_RE.sub("", value)
    if len(text) > _EXCEL_CELL_MAX:
        keep = _EXCEL_CELL_MAX - _CLIP_MARKER_RESERVE
        omitted = len(text) - keep
        text = text[:keep] + f"… [truncated {omitted} chars]"
    return text


def _unique_sheet_name(wb: Workbook, base: str) -> str:
    existing = {name.lower() for name in wb.sheetnames}
    if base.lower() not in existing:
        return base
    index = 2
    while True:
        suffix = f"_{index}"
        candidate = base[: SHEET_NAME_MAX_LEN - len(suffix)] + suffix
        if candidate.lower() not in existing:
            return candidate
        index += 1


def _rulebox_detail_entry(box, number: int = 0) -> str:
    """Detailed text for one first-sheet rulebox cell entry.

    Mirrors the overview rule text (attInvestigator) when several boxes
    share one column: entries are numbered (`1.Title`), and paused boxes
    carry the `(🚫Paused)` marker on their title line. The Ruleboxes sheet
    keeps its separate Order/Status columns and plain detailed text.
    """
    title_text = _rulebox_title(box)
    params_text = _format_rulebox_params(box)
    if not title_text and not params_text:
        return ""
    if getattr(box, "paused", False):
        if title_text:
            title_text = f"{title_text}(🚫Paused)"
        else:
            first, sep, rest = params_text.partition("\n")
            params_text = f"{first}(🚫Paused){sep}{rest}"
    if number:
        if title_text:
            title_text = f"{number}.{title_text}"
        else:
            first, sep, rest = params_text.partition("\n")
            params_text = f"{number}.{first}{sep}{rest}"
    return "\n".join(part for part in (title_text, params_text) if part)


def _rulebox_detail_map(ruleboxes) -> dict[tuple[str, str], str]:
    """Map (stage, attribute-lower) to detailed text for first-sheet cells."""
    grouped: dict[tuple[str, str], list] = {}
    for box in ruleboxes or ():
        stage = str(getattr(box, "stage", "") or "")
        attr = str(getattr(box, "attribute", "") or "").strip().lower()
        if not stage or not attr:
            continue
        grouped.setdefault((stage, attr), []).append(box)
    result: dict[tuple[str, str], str] = {}
    for key, boxes in grouped.items():
        # Number only when the column has several boxes, like the original
        # attInvestigator summary text; a single box stays unnumbered.
        numbered = len(boxes) > 1
        parts = []
        for index, box in enumerate(boxes, start=1):
            detail = _rulebox_detail_entry(box, index if numbered else 0)
            if detail:
                parts.append(detail)
        if parts:
            result[key] = "\n\n".join(parts)
    return result


def _connection_labels(
    result: ChannelResult,
    attr_row: list[str],
    is_twig_row: bool,
) -> tuple[str, str]:
    """Return (Import Connection, Export Connection) labels for one row.

    Empty attrs mean there is no edge -> em dash. ``Warning Connection``
    (missing/placeholder source) takes precedence over Main/Sub. Main/Sub
    edges into a column whose rulebox detail page was confirmed empty
    become ``Error Connection``. Synthetic Twig rows label the synthetic
    edge (the pair absent from the parsed graph) as ``Twig Reference``,
    while any real edge they carry still shows its Main/Sub status.
    """
    has_export = bool(result.has_export)
    imp = str(attr_row[0]).strip() if len(attr_row) > 0 and attr_row[0] is not None else ""
    inter = str(attr_row[2]).strip() if len(attr_row) > 2 and attr_row[2] is not None else ""
    exp = (
        str(attr_row[4]).strip()
        if has_export and len(attr_row) > 4 and attr_row[4] is not None
        else ""
    )

    conn_map = getattr(result, "connections", None)
    empty = getattr(result, "empty_ruleboxes", None) or set()

    imp_status = STATUS_NONE
    if imp and inter:
        base = (
            conn_map.import_status(imp, inter)
            if conn_map is not None
            else None
        )
        if base == STATUS_WARNING:
            imp_status = STATUS_WARNING
        elif base in (STATUS_MAIN, STATUS_SUB):
            if (STAGE_INTERMEDIATE, inter.lower()) in empty:
                imp_status = STATUS_ERROR
            else:
                imp_status = base
        elif is_twig_row:
            imp_status = STATUS_TWIG
        elif base:
            imp_status = base

    exp_status = ""
    if has_export:
        exp_status = STATUS_NONE
        if inter and exp:
            base = (
                conn_map.export_status(inter, exp)
                if conn_map is not None
                else None
            )
            if base == STATUS_WARNING:
                exp_status = STATUS_WARNING
            elif base in (STATUS_MAIN, STATUS_SUB):
                if (STAGE_EXPORT, exp.lower()) in empty:
                    exp_status = STATUS_ERROR
                else:
                    exp_status = base
            elif is_twig_row:
                exp_status = STATUS_TWIG
            elif base:
                exp_status = base
    return imp_status, exp_status


def _write_channel_block(sheet: Worksheet, row: int, result: ChannelResult) -> int:
    """Write one channel block; return the row index after the block."""
    sel = result.selection
    header = HEADER_6 if result.has_export else HEADER_4
    last_col = len(header)
    detail_map = _rulebox_detail_map(getattr(result, "ruleboxes", None))
    table = _StyleTable(sheet.parent)

    title_text = f"{sel.channel_id}  |  {sel.channel_name}  |  {sel.dataflow_url}"
    anchor = sheet.cell(row=row, column=1, value=title_text)
    anchor._style = table.array(
        font=TITLE_FONT,
        fill=TITLE_FILL,
        border=CELL_BORDER,
        alignment=TITLE_ALIGN,
    )
    sheet.merge_cells(
        start_row=row,
        start_column=1,
        end_row=row,
        end_column=last_col,
    )
    sheet.row_dimensions[row].height = ROW_HEIGHT_TITLE
    row += 1

    for col, text in enumerate(header, start=1):
        cell = sheet.cell(row=row, column=col, value=text)
        fill = _HEADER_COLUMN_FILLS.get(text)
        if fill is not None:
            cell._style = table.array(
                font=HEADER_WHITE_FONT,
                fill=fill,
                border=CELL_BORDER,
                alignment=HEADER_ALIGN,
            )
        else:
            cell._style = table.array(
                font=HEADER_DEFAULT_FONT,
                border=CELL_BORDER,
                alignment=HEADER_ALIGN,
            )
    sheet.row_dimensions[row].height = ROW_HEIGHT_HEADER
    row += 1

    for index, attr_row in enumerate(result.rows or []):
        is_twig_row = index in result.twig_rows
        highlight_import, highlight_inter = _orphan_flags(attr_row)
        imp_status, exp_status = _connection_labels(
            result, attr_row, is_twig_row
        )

        # Replace the Rule / Export Rule summary titles with full detailed
        # rulebox text when the corresponding boxes were retrieved.
        # Keyed by 0-based attr_row index; the output column is derived
        # below because connection columns are inserted between them.
        detailed_by_attr: dict[int, str] = {}
        for attr_index, stage, attr_column in (
            (1, "intermediate", 2),
            (3, "export", 4),
        ):
            if attr_column >= len(attr_row):
                continue
            attr_key = str(attr_row[attr_column] or "").strip().lower()
            if not attr_key:
                continue
            detail = detail_map.get((stage, attr_key))
            if detail:
                detailed_by_attr[attr_index] = detail

        # Build output cells: insert Import Connection right after Import
        # (before Rule) and Export Connection right after Intermediate
        # (before Export Rule) on 6-column layouts.
        cells: list[tuple[object, str, str, int | None]] = []
        for attr_index, value in enumerate(attr_row):
            if attr_index == 1:
                cells.append((imp_status, "connection", imp_status, None))
            if attr_index == 3 and result.has_export:
                cells.append((exp_status, "connection", exp_status, None))
            if attr_index in detailed_by_attr:
                cells.append(
                    (
                        _excel_safe(detailed_by_attr[attr_index]),
                        "detail",
                        "",
                        attr_index,
                    )
                )
            else:
                cell_value = None if value in ("", " ") else value
                cells.append((cell_value, "data", "", attr_index))

        detail_lines: list[int] = []
        for col, (value, kind, state, origin) in enumerate(cells, start=1):
            cell = sheet.cell(row=row, column=col, value=value)
            is_detail = kind == "detail"
            if is_detail:
                if isinstance(value, str) and value.startswith("="):
                    # Keep text values as text, never as formulas.
                    cell.data_type = "s"
                if isinstance(value, str):
                    detail_lines.append(_estimate_lines(value, 34))

            if is_twig_row:
                # Rows added by core.twig (Text Template references).
                fill, font = GREEN_FILL, DATA_FONT
            elif kind == "connection":
                fill = _CONNECTION_FILLS.get(state)
                font = _CONNECTION_FONTS.get(state, DATA_FONT)
            elif origin == 0 and highlight_import:
                fill, font = PURPLE_FILL, DATA_WHITE_FONT
            elif origin == 2 and highlight_inter:
                fill, font = PURPLE_FILL, DATA_WHITE_FONT
            else:
                fill, font = None, DATA_FONT

            cell._style = table.array(
                font=font,
                fill=fill,
                border=CELL_BORDER,
                alignment=_RULEBOX_TEXT_ALIGN if is_detail else DATA_ALIGN,
            )

        height = ROW_HEIGHT_DATA
        if detail_lines:
            height = min(
                409,
                max(ROW_HEIGHT_DATA, 14.5 * max(detail_lines) + 4),
            )
        sheet.row_dimensions[row].height = height
        row += 1

    return row


def _orphan_flags(attr_row: list[str]) -> tuple[bool, bool]:
    if len(attr_row) < 3:
        return False, False
    import_val = attr_row[0]
    inter_val = attr_row[2]
    if import_val == " " and inter_val != " ":
        return False, True
    if import_val != " " and inter_val == " ":
        return True, False
    return False, False


# ---------------------------------------------------------------------------
# Errors workbook
# ---------------------------------------------------------------------------


def _write_errors_file(out_path: Path, failed: list[ChannelResult]) -> None:
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Errors"
    sheet.freeze_panes = "A2"

    headers = [
        "Project",
        "Site",
        "Channel",
        "Channel ID",
        "URL",
        "Error",
    ]
    for i in range(1, len(headers) + 1):
        sheet.column_dimensions[get_column_letter(i)].width = 30

    for col, text in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col, value=text)
        cell.font = HEADER_DEFAULT_FONT
        cell.fill = ERROR_HEADER_FILL
        cell.alignment = HEADER_ALIGN
        cell.border = CELL_BORDER
    sheet.row_dimensions[1].height = ROW_HEIGHT_HEADER

    for i, result in enumerate(failed, start=2):
        sel = result.selection
        values = [
            sel.project_name,
            sel.site_name,
            sel.channel_name,
            sel.channel_id,
            sel.dataflow_url,
            result.error,
        ]
        for col, value in enumerate(values, start=1):
            cell = sheet.cell(row=i, column=col, value=value)
            cell.font = DATA_FONT
            cell.alignment = DATA_ALIGN
            cell.border = CELL_BORDER
        sheet.row_dimensions[i].height = ROW_HEIGHT_DATA

    try:
        wb.save(out_path)
    except OSError as exc:
        raise ReportError(f"cannot write {out_path}: {exc}") from exc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _apply_column_widths(sheet: Worksheet, has_export: bool = True) -> None:
    header = HEADER_6 if has_export else HEADER_4
    for i, text in enumerate(header, start=1):
        width = (
            CONNECTION_COLUMN_WIDTH
            if text in (IMPORT_CONNECTION_HEADER, EXPORT_CONNECTION_HEADER)
            else COLUMN_WIDTH
        )
        sheet.column_dimensions[get_column_letter(i)].width = width


def _sanitize_filename(name: str, fallback_id: str) -> str:
    """
    Turn a channel name into a valid Windows filename (no extension).

    - empty / all-invalid -> fallback_id
    - replace invalid chars with '_'
    - truncate to FILENAME_MAX_LEN, then strip trailing '.' and ' '
    - if the result is empty (pathological), fall back to 'unnamed'
    """
    cleaned = (name or "").strip().translate(_INVALID_FILENAME_CHARS)
    cleaned = cleaned.rstrip(". ")

    if not cleaned:
        cleaned = (fallback_id or "").strip().translate(_INVALID_FILENAME_CHARS)
        cleaned = cleaned.rstrip(". ")

    cleaned = cleaned[:FILENAME_MAX_LEN].rstrip(". ")
    return cleaned or "unnamed"


def _unique_site_dirname(base: str, site_id: str, used: set[str]) -> str:
    """
    Return a unique site folder name inside one project directory.

    The first site keeps its sanitized name; a later site with the same
    name gets ``__{site_id}`` appended (plus a counter if that is taken
    too). Names longer than FILENAME_MAX_LEN are truncated from the base.
    ``used`` stores case-folded keys so folders that differ only by case
    do not collide on Windows.
    """
    key = base.casefold()
    if key not in used:
        used.add(key)
        return base

    suffix = f"__{site_id}" if site_id else ""
    max_base = max(1, FILENAME_MAX_LEN - len(suffix))
    with_id = f"{base[:max_base]}{suffix}"
    if with_id.casefold() not in used:
        used.add(with_id.casefold())
        return with_id

    counter = 2
    while True:
        counter_suffix = f"{suffix}_{counter}"
        max_base = max(1, FILENAME_MAX_LEN - len(counter_suffix))
        candidate = f"{base[:max_base]}{counter_suffix}"
        if candidate.casefold() not in used:
            used.add(candidate.casefold())
            return candidate
        counter += 1


def _unique_filename(base: str, channel_id: str, used: set[str]) -> str:
    """
    Return a unique filename stem, reserving it in `used`.

    Order of preference:
        1. base
        2. base__{channel_id}
        3. base__{channel_id}_2, _3, ...

    Filenames longer than FILENAME_MAX_LEN are truncated from the base,
    preserving the suffix. ``used`` stores case-folded keys because the
    target filesystem (Windows) is case-insensitive.
    """
    if base.casefold() not in used:
        used.add(base.casefold())
        return base

    suffix = f"__{channel_id}"
    max_base = max(1, FILENAME_MAX_LEN - len(suffix))
    candidate_base = base[:max_base]

    with_id = f"{candidate_base}{suffix}"
    if with_id.casefold() not in used:
        used.add(with_id.casefold())
        return with_id

    counter = 2
    while True:
        counter_suffix = f"{suffix}_{counter}"
        max_base = max(1, FILENAME_MAX_LEN - len(counter_suffix))
        candidate = f"{base[:max_base]}{counter_suffix}"
        if candidate.casefold() not in used:
            used.add(candidate.casefold())
            return candidate
        counter += 1


def _sanitize_sheet_name(name: str, fallback_id: str) -> str:
    """
    Turn a channel name into a valid Excel sheet name.

    - empty / all-invalid -> fallback_id
    - replace Excel-invalid chars with '_'
    - truncate to SHEET_NAME_MAX_LEN, then strip leading/trailing "'"
    - if the result is empty (pathological), fall back to 'unnamed'
    """
    cleaned = (name or "").strip().translate(_INVALID_SHEET_CHARS)
    cleaned = cleaned.strip("'")

    if not cleaned:
        cleaned = (fallback_id or "").strip().translate(_INVALID_SHEET_CHARS)
        cleaned = cleaned.strip("'")

    cleaned = cleaned[:SHEET_NAME_MAX_LEN].strip("'")
    return cleaned or "unnamed"
