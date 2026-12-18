from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from attInvestigator import ColumnFilterBuilder

from . import rulebox
from .models import ChannelResult
from .settings import section

_report = section("report")

HEADER_6 = [
    "Import",
    "Rule",
    "Intermediate",
    "Export Rule",
    "Export",
    "Data Source",
]
HEADER_4 = [
    "Import",
    "Rule",
    "Intermediate",
    "Data Source",
]

MAX_COLUMNS = 6
COLUMN_WIDTH = 36
ROW_HEIGHT_DATA = 18
ROW_HEIGHT_HEADER = 22
ROW_HEIGHT_TITLE = 22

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


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def write_reports(
    results: list[ChannelResult],
    out_dir: Path | str,
) -> list[Path]:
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

    written: list[Path] = []
    used_filenames: set[str] = set()

    for result in succeeded:
        # Organize output files into subfolders by project name
        raw_project = result.selection.project_name or "unknown_project"
        safe_project = _sanitize_filename(raw_project, "unknown_project")

        project_dir = directory / safe_project
        try:
            project_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ReportError(
                f"cannot create project directory {project_dir}: {exc}"
            ) from exc

        base = _sanitize_filename(
            result.selection.channel_name,
            result.selection.channel_id,
        )
        unique = _unique_filename(base, result.selection.channel_id, used_filenames)

        out_path = project_dir / f"{unique}__{timestamp}.xlsx"
        _write_single_channel(out_path, result)
        written.append(out_path)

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
    _apply_column_widths(sheet)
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


def _write_rulebox_header(sheet: Worksheet, headers: list[str]) -> None:
    for col, text in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col, value=text)
        cell.font = HEADER_WHITE_FONT
        cell.fill = _RULEBOX_HEADER_FILL
        cell.alignment = HEADER_ALIGN
        cell.border = CELL_BORDER
    sheet.row_dimensions[1].height = ROW_HEIGHT_HEADER


def _write_ruleboxes_sheet(wb: Workbook, result: ChannelResult, ruleboxes) -> None:
    """Append a Ruleboxes sheet: one row per applied rulebox card."""
    title = _unique_sheet_name(wb, RULEBOX_SHEET_NAME)
    sheet = wb.create_sheet(title)
    sheet.freeze_panes = "A2"

    _write_rulebox_header(sheet, RULEBOX_HEADERS)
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
        _write_rulebox_row(sheet, row, values)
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
    """Write one flat Ruleboxes sheet across channels; None when no boxes."""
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

    wb = Workbook()
    sheet = wb.active
    sheet.title = RULEBOX_SHEET_NAME
    sheet.freeze_panes = "A2"
    _write_rulebox_header(sheet, RULEBOX_SUMMARY_HEADERS)
    for i, width in enumerate(_RULEBOX_SUMMARY_WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width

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
            _write_rulebox_row(
                sheet, row, values, wrap_cols=_RULEBOX_SUMMARY_WRAP_COLS
            )
            sheet.row_dimensions[row].height = _rulebox_row_height(
                title_text, description, detailed_text
            )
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
) -> None:
    for col, value in enumerate(values, start=1):
        cell = sheet.cell(row=row, column=col, value=_excel_safe(value))
        if isinstance(cell.value, str) and cell.value.startswith("="):
            # Keep text values as text, never as formulas.
            cell.data_type = "s"
        cell.font = DATA_FONT
        if col in wrap_cols:
            cell.alignment = _RULEBOX_TEXT_ALIGN
        else:
            cell.alignment = DATA_ALIGN
        cell.border = CELL_BORDER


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


def _write_channel_block(sheet: Worksheet, row: int, result: ChannelResult) -> int:
    """Write one channel block; return the row index after the block."""
    sel = result.selection
    header = HEADER_6 if result.has_export else HEADER_4
    last_col = len(header)

    title_text = f"{sel.channel_id}  |  {sel.channel_name}  |  {sel.dataflow_url}"
    anchor = sheet.cell(row=row, column=1)
    anchor.value = title_text
    anchor.font = TITLE_FONT
    anchor.alignment = TITLE_ALIGN
    anchor.fill = TITLE_FILL
    anchor.border = CELL_BORDER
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
        cell.alignment = HEADER_ALIGN
        cell.border = CELL_BORDER
        fill = _HEADER_COLUMN_FILLS.get(text)
        if fill is not None:
            cell.fill = fill
            cell.font = HEADER_WHITE_FONT
        else:
            cell.font = HEADER_DEFAULT_FONT
    sheet.row_dimensions[row].height = ROW_HEIGHT_HEADER
    row += 1

    for index, attr_row in enumerate(result.rows or []):
        is_twig_row = index in result.twig_rows
        highlight_import, highlight_inter = _orphan_flags(attr_row)
        for col, value in enumerate(attr_row, start=1):
            cell_value = None if value in ("", " ") else value
            cell = sheet.cell(row=row, column=col, value=cell_value)
            cell.alignment = DATA_ALIGN
            cell.border = CELL_BORDER
            if is_twig_row:
                # Rows added by core.twig (Text Template references).
                cell.fill = GREEN_FILL
                cell.font = DATA_FONT
            elif col == 1 and highlight_import:
                cell.fill = PURPLE_FILL
                cell.font = DATA_WHITE_FONT
            elif col == 3 and highlight_inter:
                cell.fill = PURPLE_FILL
                cell.font = DATA_WHITE_FONT
            else:
                cell.font = DATA_FONT
        sheet.row_dimensions[row].height = ROW_HEIGHT_DATA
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


def _apply_column_widths(sheet: Worksheet) -> None:
    for i in range(1, MAX_COLUMNS + 1):
        sheet.column_dimensions[get_column_letter(i)].width = COLUMN_WIDTH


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


def _unique_filename(base: str, channel_id: str, used: set[str]) -> str:
    """
    Return a unique filename stem, reserving it in `used`.

    Order of preference:
        1. base
        2. base__{channel_id}
        3. base__{channel_id}_2, _3, ...

    Filenames longer than FILENAME_MAX_LEN are truncated from the base,
    preserving the suffix.
    """
    if base not in used:
        used.add(base)
        return base

    suffix = f"__{channel_id}"
    max_base = max(1, FILENAME_MAX_LEN - len(suffix))
    candidate_base = base[:max_base]

    with_id = f"{candidate_base}{suffix}"
    if with_id not in used:
        used.add(with_id)
        return with_id

    counter = 2
    while True:
        counter_suffix = f"{suffix}_{counter}"
        max_base = max(1, FILENAME_MAX_LEN - len(counter_suffix))
        candidate = f"{base[:max_base]}{counter_suffix}"
        if candidate not in used:
            used.add(candidate)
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
