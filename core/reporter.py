from __future__ import annotations

import hashlib
import multiprocessing
import os
import posixpath
import re
import threading
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Callable, Mapping, Sequence
from xml.sax.saxutils import escape as _xml_escape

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
from .models import CANCELLED_ERROR, ChannelResult, Selection
from .settings import on_reload, section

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


def _refresh_from_settings() -> None:
    """Re-derive report names/timestamps after ``settings.reload_settings``."""
    global _report, TIMESTAMP_FORMAT, ERRORS_FILENAME
    global RULEBOX_SHEET_NAME, RULEBOX_SUMMARY_PREFIX
    _report = section("report")
    TIMESTAMP_FORMAT = str(_report.get("timestamp_format", TIMESTAMP_FORMAT))
    ERRORS_FILENAME = str(_report.get("errors_filename", ERRORS_FILENAME))
    RULEBOX_SHEET_NAME = str(
        _report.get("rulebox_sheet_name", RULEBOX_SHEET_NAME)
    )
    RULEBOX_SUMMARY_PREFIX = str(
        _report.get("rulebox_summary_prefix", RULEBOX_SUMMARY_PREFIX)
    )


on_reload(_refresh_from_settings)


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
# Keep the in-cell truncation header compact enough to leave most of the
# cell for actual content while still listing every rulebox title.
_TRUNCATION_HEADER_MAX = _EXCEL_CELL_MAX // 2

# List-valued rulebox parameters (newline separated values) are rendered as
# a short preview in workbook cells when they exceed the configured
# thresholds; their full values are stored row-by-row in a per-feed
# ``Rulebox Lists`` sheet. Names and thresholds live in
# ``report.rulebox_lists`` in settings.json (defaults below).
_RULEBOX_LISTS_DEFAULTS: dict[str, object] = {
    "sheet_name": "Rulebox Lists",
    "param_names": ("search", "input", "search_values"),
    "min_values": 100,
    "min_chars": 5000,
    "preview_values": 10,
    "preview_max_chars": 500,
}
_RULEBOX_LIST_HEADERS = [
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
]
_RULEBOX_LIST_WIDTHS = [16, 14, 12, 28, 7, 36, 10, 12, 8, 60]
# Rows buffered before one write when streaming a Rulebox Lists sheet.
_LIST_SHEET_FLUSH_ROWS = 2000
# Namespace URIs used to resolve a worksheet's XML part in a saved xlsx.
_XLSX_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLSX_REL_NS = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
)


class ReportError(Exception):
    """Raised when a workbook cannot be written."""


@dataclass
class _TruncationStats:
    """Per-workbook summary of cells clipped at Excel's 32,767-char limit."""

    cells: int = 0
    max_omitted: int = 0
    worst_label: str = ""

    def add(self, omitted: int, label: str = "") -> None:
        if omitted <= 0:
            return
        self.cells += 1
        if omitted > self.max_omitted:
            self.max_omitted = omitted
            self.worst_label = label

    def merge(self, other: "_TruncationStats") -> None:
        """Fold counts from a temporary stats object into this one."""
        if not other.cells:
            return
        self.cells += other.cells
        if other.max_omitted > self.max_omitted:
            self.max_omitted = other.max_omitted
            self.worst_label = other.worst_label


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


# Called after each planned channel feed is written or skipped:
# on_progress(done, total, selection, status) with status "written" or
# "cancelled" (same shape as pipeline's on_progress callback).
WriteProgressFn = Callable[[int, int, Selection, str], None]


def _site_key_for(directory: Path, sel: Selection) -> tuple[Path, str]:
    """Site grouping key: (project report dir, site id or name)."""
    raw_project = sel.project_name or "unknown_project"
    project_dir = directory / _sanitize_filename(
        raw_project, "unknown_project"
    )
    return (project_dir, sel.site_id or sel.site_name or "")


def write_reports(
    results: list[ChannelResult],
    out_dir: Path | str,
    *,
    workers: int | None = None,
    group_by_site: bool | None = None,
    on_warning: Callable[[str], None] | None = None,
    on_progress: WriteProgressFn | None = None,
    cancel_event: threading.Event | None = None,
    site_rule_mapping_only: bool = False,
    rulebox_attrs: Sequence[str] = (),
    rulebox_attr_match: str = "exact",
) -> list[Path]:
    """Write one workbook per successful channel plus optional summary.

    ``group_by_site`` defaults to ``report.group_by_site`` from settings.
    True writes ``{out_dir}/{project}/{site}/``; False keeps
    ``{out_dir}/{project}/``. The Ruleboxes summary and ``_errors.xlsx``
    always stay at the root of ``out_dir``.

    Cells whose text exceeds Excel's 32,767-character cell limit are
    clipped with an in-cell warning. Long list-valued rulebox parameters
    are summarised in cells (with their ``List Ref`` and a ``Full list:``
    location line) and stored row-by-row; thresholds come from
    ``report.rulebox_lists`` in settings.json. Intermediate-stage lists
    are site-level: feeds of one site share one workbook (placed in the
    site folder when ``group_by_site`` is True, otherwise in the project
    folder with a site prefix), while each feed workbook's ``Rulebox
    Lists`` sheet keeps only its own non-intermediate (export) lists.
    The ``Full list:`` line names that shared file for intermediate
    lists and the sheet only for export lists (which live in the feed
    workbook itself). ``on_warning``
    receives the same ``[WARN]`` lines that are printed to stdout (CLI)
    so the GUI can log them; the return value stays the list of written
    workbook paths (channel reports, shared list workbooks, summary).

    ``on_progress(done, total, selection, status)`` is called once per
    planned channel feed in input order. When ``cancel_event`` is set,
    feeds that have not started are skipped and marked with
    ``error='ERROR: cancelled'`` (they are not treated as failures);
    feeds already being written finish normally.

    When ``site_rule_mapping_only`` is True, writing is delegated to
    :mod:`core.site_mapping` instead: one 7-column mapping workbook per
    site (plus ``_errors.xlsx``), using ``rulebox_attrs`` and
    ``rulebox_attr_match`` to filter retained chains and label no-rule
    feeds. ``workers`` and ``group_by_site`` are unused in that mode.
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
    cfg = _list_config()

    if site_rule_mapping_only:
        # Deferred import: core.site_mapping reuses the helpers in this
        # module, so it must only load once reporter is fully defined.
        from . import site_mapping

        return site_mapping.write_site_mapping_reports(
            results,
            directory,
            timestamp=timestamp,
            attrs=rulebox_attrs,
            attr_match=rulebox_attr_match,
            cfg=cfg,
            on_warning=on_warning,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )

    succeeded = [r for r in results if r.succeeded]
    failed = [r for r in results if r.error is not None and not r.cancelled]

    planned_tasks: list[tuple[Path, ChannelResult, tuple[Path, str]]] = []
    used_filenames: dict[Path, set[str]] = {}
    used_site_dirs: dict[Path, set[str]] = {}
    site_dirs: dict[tuple[Path, str], Path] = {}
    # (target_dir, site_name, site_id) per (project_dir, site key); used to
    # place the shared intermediate Rulebox Lists workbook per site.
    site_targets: dict[tuple[Path, str], tuple[Path, str, str]] = {}

    for result in succeeded:
        sel = result.selection
        # Organize output files into subfolders by project, optionally by
        # site as well (one shared folder per site inside the project).
        raw_project = sel.project_name or "unknown_project"
        safe_project = _sanitize_filename(raw_project, "unknown_project")
        project_dir = directory / safe_project
        site_key = _site_key_for(directory, sel)

        if group_by_site:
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
        site_targets.setdefault(
            site_key, (target_dir, sel.site_name, sel.site_id)
        )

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
        planned_tasks.append((out_path, result, site_key))

    # Plan the shared intermediate list workbooks before writing channel
    # reports so their compact list previews can name the file. Only
    # sites with at least one written feed get a workbook afterwards.
    shared_plan = _plan_shared_rulebox_lists(
        directory,
        succeeded,
        site_targets,
        used_filenames,
        timestamp,
        group_by_site=group_by_site,
        cfg=cfg,
    )
    shared_files = {plan.site_key: plan.path.name for plan in shared_plan}
    tasks: list[tuple[Path, ChannelResult, _ListTargets]] = []
    for out_path, result, site_key in planned_tasks:
        targets = _ListTargets(
            shared_file=shared_files.get(site_key, ""),
            export_sheet=cfg.sheet_name,
        )
        tasks.append((out_path, result, targets))

    channel_stats = _write_channel_reports(
        tasks,
        workers=workers,
        on_progress=on_progress,
        cancel_event=cancel_event,
    )
    written_tasks: list[tuple[Path, ChannelResult]] = []
    written_results: list[ChannelResult] = []
    written_stats: list[_TruncationStats] = []
    written_site_keys: set[tuple[Path, str]] = set()
    for (out_path, result, _targets), stats in zip(tasks, channel_stats):
        if stats is None:
            # Skipped because the run was cancelled: no report was written.
            result.error = CANCELLED_ERROR
            continue
        written_tasks.append((out_path, result))
        written_results.append(result)
        written_stats.append(stats)
        written_site_keys.add(_site_key_for(directory, result.selection))
    written: list[Path] = [out_path for out_path, _result in written_tasks]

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

    shared_tasks = [
        (plan.path, plan.entries)
        for plan in shared_plan
        if plan.site_key in written_site_keys
    ]
    shared_stats: list[tuple[Path, _TruncationStats]] = []
    if shared_tasks:
        for out_path, stats in _write_shared_rulebox_lists_files(
            shared_tasks, workers=workers, cfg=cfg
        ):
            written.append(out_path)
            shared_stats.append((out_path, stats))

    summary_path, summary_stats = _write_rulebox_summary(
        directory, written_results, timestamp, shared_files=shared_files
    )
    if summary_path is not None:
        written.append(summary_path)

    _emit_truncation_warnings(
        written_tasks,
        written_stats,
        summary_stats,
        on_warning,
        shared_stats=shared_stats,
    )

    return written


def _write_channel_reports(
    tasks: list[tuple[Path, ChannelResult, _ListTargets]],
    *,
    workers: int | None = None,
    on_progress: WriteProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> list[_TruncationStats | None]:
    """Write per-channel workbooks, spread over worker processes.

    ``workers`` None reads ``report.write_workers``; 0 or less picks an
    automatic count (CPU count capped at ``MAX_AUTO_WRITE_WORKERS``); 1
    forces serial writes. Workbook building is CPU-bound (and holds the
    GIL), so a process pool is used instead of threads. Output order is
    already fixed by ``tasks``; the returned truncation stats match it,
    with ``None`` for feeds skipped because ``cancel_event`` was set. Tasks
    are submitted one worker slot at a time so cancellation prevents
    unstarted feeds from being written at all.
    """
    if not tasks:
        return []
    count = _resolve_write_workers(workers, len(tasks))
    if count <= 1 or _is_cancelled(cancel_event):
        return _write_channel_reports_serial(
            tasks, on_progress=on_progress, cancel_event=cancel_event
        )

    # Spawn explicitly: the pipeline runs inside a Qt worker thread, and
    # forking a multithreaded process is unsafe (and spawn is the Windows
    # default anyway).
    context = multiprocessing.get_context("spawn")
    outcomes: list[_TruncationStats | None] = [None] * len(tasks)
    statuses: dict[int, str] = {}
    reported = 0

    def emit_ready() -> None:
        nonlocal reported
        while reported in statuses:
            status = statuses[reported]
            selection = tasks[reported][1].selection
            reported += 1
            _notify_write_progress(
                on_progress, reported, len(tasks), selection, status
            )

    try:
        with ProcessPoolExecutor(
            max_workers=count, mp_context=context
        ) as executor:
            pending: dict[object, int] = {}
            next_index = 0

            def submit_next() -> None:
                nonlocal next_index
                while (
                    len(pending) < count
                    and next_index < len(tasks)
                    and not _is_cancelled(cancel_event)
                ):
                    future = executor.submit(
                        _write_channel_task, tasks[next_index]
                    )
                    pending[future] = next_index
                    next_index += 1

            submit_next()
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    index = pending.pop(future)
                    _path, stats = future.result()
                    outcomes[index] = stats
                    statuses[index] = "written"
                    emit_ready()
                submit_next()
            if _is_cancelled(cancel_event) and next_index < len(tasks):
                for index in range(next_index, len(tasks)):
                    statuses[index] = "cancelled"
                next_index = len(tasks)
            emit_ready()
        return outcomes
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
        for index, (out_path, result, targets) in enumerate(tasks):
            if index in statuses:
                continue
            if _is_cancelled(cancel_event):
                statuses[index] = "cancelled"
            else:
                outcomes[index] = _write_single_channel(
                    out_path, result, targets
                )
                statuses[index] = "written"
            emit_ready()
        return outcomes


def _write_channel_reports_serial(
    tasks: list[tuple[Path, ChannelResult, _ListTargets]],
    *,
    on_progress: WriteProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> list[_TruncationStats | None]:
    total = len(tasks)
    outcomes: list[_TruncationStats | None] = []
    for index, (out_path, result, targets) in enumerate(tasks):
        if _is_cancelled(cancel_event):
            outcomes.append(None)
            _notify_write_progress(
                on_progress,
                index + 1,
                total,
                result.selection,
                "cancelled",
            )
            continue
        stats = _write_single_channel(out_path, result, targets)
        outcomes.append(stats)
        _notify_write_progress(
            on_progress,
            index + 1,
            total,
            result.selection,
            "written",
        )
    return outcomes


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _notify_write_progress(
    on_progress: WriteProgressFn | None,
    done: int,
    total: int,
    selection: Selection,
    status: str,
) -> None:
    if on_progress is None:
        return
    try:
        on_progress(done, total, selection, status)
    except Exception:  # noqa: BLE001
        pass


def _write_channel_task(
    task: tuple[Path, ChannelResult, _ListTargets],
) -> tuple[str, _TruncationStats]:
    out_path, result, targets = task
    stats = _write_single_channel(out_path, result, targets)
    return str(out_path), stats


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


def _write_single_channel(
    out_path: Path,
    result: ChannelResult,
    targets: _ListTargets | None = None,
) -> _TruncationStats:
    stats = _TruncationStats()
    wb = Workbook()
    sheet = wb.active
    sheet.title = _sanitize_sheet_name(
        result.selection.channel_name,
        result.selection.channel_id,
    )
    _apply_column_widths(sheet, result.has_export)
    sheet.freeze_panes = "A3"

    _write_channel_block(sheet, 1, result, stats=stats, targets=targets)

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
    list_plan: _ListSheetPlan | None = None
    if ruleboxes:
        try:
            _write_ruleboxes_sheet(
                wb,
                result,
                ruleboxes,
                stats=stats,
                targets=targets,
            )
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] Failed to generate rulebox sheet: {e}")

        try:
            list_plan = _prepare_rulebox_lists_sheet(wb, result)
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] Failed to generate rulebox lists sheet: {e}")

    try:
        _save_channel_workbook(wb, out_path, list_plan, stats)
    except OSError as exc:
        raise ReportError(f"cannot write {out_path}: {exc}") from exc
    return stats


def _save_channel_workbook(
    wb: Workbook,
    out_path: Path,
    list_plan: _ListSheetPlan | None,
    stats: _TruncationStats,
) -> None:
    """Save one channel workbook, streaming its Rulebox Lists sheet.

    Without a list sheet openpyxl saves directly. With one, the workbook
    is serialised with a single placeholder list row and the list rows
    are then streamed into the saved zip (see ``_write_raw_list_sheet``);
    if streaming fails unexpectedly, the sheet is filled with openpyxl
    instead so the channel report is still complete.
    """
    if list_plan is None:
        wb.save(out_path)
        return
    buffer = BytesIO()
    wb.save(buffer)
    raw_stats = _TruncationStats()
    try:
        _write_raw_list_sheet(
            buffer.getvalue(),
            out_path,
            list_plan.title,
            list_plan.entries,
            raw_stats,
        )
    except ReportError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(
            "[WARN] Failed to generate rulebox lists sheet: "
            f"{exc}; falling back to openpyxl"
        )
        try:
            _fill_rulebox_lists_sheet(
                wb, wb[list_plan.title], list_plan.entries, stats=stats
            )
        except Exception as fill_exc:  # noqa: BLE001
            print(f"[WARN] Failed to generate rulebox lists sheet: {fill_exc}")
        try:
            wb.save(out_path)
        except OSError as exc:
            raise ReportError(f"cannot write {out_path}: {exc}") from exc
        return
    stats.merge(raw_stats)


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


def _normalize_param_value(raw_value) -> str:
    return str(raw_value or "").replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class _ListConfig:
    """List-compaction settings (``report.rulebox_lists`` in settings)."""

    sheet_name: str
    param_names: frozenset[str]
    min_values: int
    min_chars: int
    preview_values: int
    preview_max_chars: int


def _list_config() -> _ListConfig:
    """Read ``report.rulebox_lists``; missing/invalid keys use defaults."""
    raw = _report.get("rulebox_lists")
    raw = raw if isinstance(raw, dict) else {}

    def int_setting(key: str) -> int:
        value = raw.get(key, _RULEBOX_LISTS_DEFAULTS[key])
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return int(_RULEBOX_LISTS_DEFAULTS[key])

    names = raw.get("param_names", _RULEBOX_LISTS_DEFAULTS["param_names"])
    if isinstance(names, str):
        names = [names]
    try:
        param_names = frozenset(
            str(name).strip().lower()
            for name in names
            if str(name).strip()
        )
    except TypeError:
        param_names = frozenset()
    if not param_names:
        param_names = frozenset(
            str(name).lower()
            for name in _RULEBOX_LISTS_DEFAULTS["param_names"]
        )
    sheet_name = str(
        raw.get("sheet_name", _RULEBOX_LISTS_DEFAULTS["sheet_name"]) or ""
    ).strip()
    if not sheet_name:
        sheet_name = str(_RULEBOX_LISTS_DEFAULTS["sheet_name"])
    return _ListConfig(
        sheet_name=sheet_name,
        param_names=param_names,
        min_values=int_setting("min_values"),
        min_chars=int_setting("min_chars"),
        preview_values=int_setting("preview_values"),
        preview_max_chars=int_setting("preview_max_chars"),
    )


def _list_param_values(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip()]


def _is_compact_list_param(
    name: str, text: str, cfg: _ListConfig | None = None
) -> bool:
    """True when a list-valued param is summarised in cells.

    Triggers when the value count exceeds ``min_values`` or the text
    length exceeds ``min_chars``; a non-positive ``min_chars`` disables
    the length check.
    """
    cfg = cfg or _list_config()
    if name.strip().lower() not in cfg.param_names:
        return False
    # Short-circuit before splitting: long lists almost always pass on
    # length alone, so avoid materialising thousands of lines just to
    # count them (this runs for every sheet that renders the rulebox).
    if cfg.min_chars > 0 and len(text) > cfg.min_chars:
        return bool(text.strip())
    values = _list_param_values(text)
    if not values:
        return False
    return len(values) > cfg.min_values


def _list_ref(text: str) -> str:
    """Short stable reference derived from the full list content."""
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    return f"L-{digest}"


def _list_preview(values: Sequence[str], cfg: _ListConfig | None = None) -> str:
    cfg = cfg or _list_config()
    preview = ", ".join(
        value.strip() for value in values[: cfg.preview_values]
    )
    limit = cfg.preview_max_chars
    if limit > 0 and len(preview) > limit:
        preview = preview[: limit - 1] + "…"
    return preview


@dataclass(frozen=True)
class _ListTargets:
    """Where full values of compacted lists live, shown as ``Full list:``.

    ``shared_file`` is the file name of the site-shared intermediate
    workbook (it sits in the same folder as the feed report);
    ``export_sheet`` is the title of the feed's own ``Rulebox Lists``
    sheet. An empty string omits that hint. ``column_sheets`` switches
    to the site-rule-mapping layout: a mapping of list ref to the sheet
    holding its ``List Ref <ref>`` column, rendered as
    ``sheet "<name>", column "List Ref <ref>"``.
    """

    shared_file: str = ""
    export_sheet: str = ""
    column_sheets: Mapping[str, str] | None = None


def _list_sheet_title(cfg: _ListConfig) -> str:
    """Sheet title used for a ``Rulebox Lists`` workbook."""
    return _sanitize_sheet_name(cfg.sheet_name, "Rulebox Lists")


def _list_location(
    box, cfg: _ListConfig, targets: _ListTargets, *, ref: str = ""
) -> str:
    """Human-readable location of a compacted list's full values.

    Intermediate-stage lists live in the site-shared workbook next to
    the feed report, so the file name is included; export lists live in
    the feed's own workbook, so the sheet name is enough. In the
    site-rule-mapping layout every list lives in a ``List Ref <ref>``
    column of a wide sheet in the same workbook.
    """
    if targets.column_sheets is not None:
        sheet = targets.column_sheets.get(ref) or _list_sheet_title(cfg)
        return f'sheet "{sheet}", column "List Ref {ref}"'
    stage = str(getattr(box, "stage", "") or "")
    if stage == STAGE_INTERMEDIATE:
        if not targets.shared_file:
            return ""
        return f'{targets.shared_file}, sheet "{_list_sheet_title(cfg)}"'
    sheet = targets.export_sheet or cfg.sheet_name
    return f'sheet "{sheet}"'


def _compact_list_block(
    key: str,
    text: str,
    cfg: _ListConfig | None = None,
    *,
    location: str = "",
) -> str:
    cfg = cfg or _list_config()
    values = _list_param_values(text)
    count = len(values)
    unit = "value" if count == 1 else "values"
    lines = [
        f"{key}: {count:,} {unit}, {len(text):,} chars",
        f"List Ref: {_list_ref(text)}",
    ]
    if location:
        lines.append(f"Full list: {location}")
    if cfg.preview_values > 0 and values:
        if count > cfg.preview_values:
            more = count - cfg.preview_values
            lines.append(
                f"first {cfg.preview_values}: {_list_preview(values, cfg)}, "
                f"… (+{more:,} more)"
            )
        else:
            lines.append(f"values: {_list_preview(values, cfg)}")
    return "\n".join(lines)


def _format_rulebox_params(
    box,
    *,
    cfg: _ListConfig | None = None,
    targets: _ListTargets | None = None,
) -> str:
    """Render parameters like the frontend card: one `Label: value` per line.

    Long list-valued parameters are replaced by a short preview, their
    ``List Ref`` and a ``Full list:`` location line; their full values
    live in a ``Rulebox Lists`` sheet (shared per site for
    intermediate-stage lists, in the feed workbook for export lists).
    """
    cfg = cfg or _list_config()
    if targets is None:
        targets = _ListTargets(export_sheet=cfg.sheet_name)
    lines: list[str] = []
    for param in getattr(box, "params", ()) or ():
        label = str(getattr(param, "label", "") or "").strip()
        name = str(getattr(param, "name", "") or "").strip()
        key = label or name or "param"
        value = _normalize_param_value(getattr(param, "value", ""))
        if _is_compact_list_param(name or label, value, cfg):
            ref = (
                _list_ref(value)
                if targets.column_sheets is not None
                else ""
            )
            lines.append(
                _compact_list_block(
                    key,
                    value,
                    cfg,
                    location=_list_location(box, cfg, targets, ref=ref),
                )
            )
            continue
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


def _rulebox_detailed(
    box,
    *,
    cfg: _ListConfig | None = None,
    targets: _ListTargets | None = None,
) -> str:
    """Rulebox title followed by its parameter lines in one report cell."""
    title_text = _rulebox_title(box)
    params_text = _format_rulebox_params(box, cfg=cfg, targets=targets)
    return "\n".join(part for part in (title_text, params_text) if part)


def _rulebox_display(
    box,
    *,
    cfg: _ListConfig | None = None,
    targets: _ListTargets | None = None,
) -> tuple[str, str, str]:
    """Return (title, description, detailed rulebox) for report columns."""
    title_text = _rulebox_title(box)
    description = str(getattr(box, "description", "") or "")
    detailed_text = _rulebox_detailed(box, cfg=cfg, targets=targets)
    return title_text, description, detailed_text


def _collect_rulebox_lists(
    result: ChannelResult,
    cfg: _ListConfig | None = None,
    *,
    intermediate: bool | None = None,
    seen: set[tuple] | None = None,
    values_by_ref: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Collect compacted list params of one feed in rulebox order.

    One entry per (rulebox, param) usage; identical list content shares a
    ``ref`` but keeps its own rows so every row of the ``Rulebox Lists``
    sheet is self-contained. ``intermediate`` limits the result to
    intermediate-stage entries (True) or non-intermediate/export entries
    (False); None keeps all stages. When ``seen`` is given, entries whose
    metadata and list ref were already collected are skipped before their
    values are split; ``values_by_ref`` caches the split values per ref.
    """
    cfg = cfg or _list_config()
    entries: list[dict] = []
    for box in getattr(result, "ruleboxes", None) or ():
        stage = str(getattr(box, "stage", "") or "")
        if intermediate is True and stage != STAGE_INTERMEDIATE:
            continue
        if intermediate is False and stage == STAGE_INTERMEDIATE:
            continue
        for param in getattr(box, "params", ()) or ():
            name = str(getattr(param, "name", "") or "").strip()
            label = str(getattr(param, "label", "") or "").strip()
            text = _normalize_param_value(getattr(param, "value", ""))
            if not _is_compact_list_param(name or label, text, cfg):
                continue
            ref = _list_ref(text)
            entry = {
                "ref": ref,
                "param": (name or label or "param").lower(),
                "stage": _STAGE_LABELS.get(stage, stage),
                "attribute": str(getattr(box, "attribute", "") or ""),
                "order": getattr(box, "order", ""),
                "rulebox": _rulebox_title(box),
                "box_id": str(getattr(box, "box_id", "") or "").strip(),
                "pid": str(getattr(box, "pid", "") or "").strip(),
            }
            key = (
                entry["ref"],
                entry["param"],
                entry["stage"],
                entry["attribute"],
                entry["order"],
                entry["rulebox"],
                entry["box_id"],
                entry["pid"],
            )
            if seen is not None:
                if key in seen:
                    continue
                seen.add(key)
            values = (
                values_by_ref.get(ref) if values_by_ref is not None else None
            )
            if values is None:
                values = _list_param_values(text)
                if values_by_ref is not None:
                    values_by_ref[ref] = values
            entry["values"] = values
            entries.append(entry)
    return entries


@dataclass
class _ListSheetPlan:
    """Deferred ``Rulebox Lists`` sheet content for one channel workbook."""

    title: str
    entries: list[dict]


def _list_entry_meta(entry: dict) -> list[object]:
    """Identity columns of one list block (columns A-H)."""
    return [
        entry["ref"],
        entry["param"],
        entry["stage"],
        entry["attribute"],
        entry["order"],
        entry["rulebox"],
        entry["box_id"],
        entry["pid"],
    ]


def _list_sheet_total_rows(entries: Sequence[dict]) -> int:
    return sum(len(entry["values"]) for entry in entries)


def _clip_list_cell(
    value, stats: _TruncationStats | None, label: str
) -> object:
    """Clip one list cell, counting omissions in ``stats``."""
    if not isinstance(value, str):
        return value
    safe, omitted = _clip_excel_text(value)
    if omitted and stats is not None:
        stats.add(omitted, label)
    return safe


def _prepare_list_sheet(
    wb: Workbook,
    sheet: Worksheet,
    entries: list[dict],
) -> None:
    """Write header, widths, freeze, filter and one placeholder data row.

    The placeholder registers the data style in the workbook and gives the
    streamed XML writer a template for the header row and style id; row 2
    is overwritten by the streamed rows on save. Truncation stats are not
    updated here because every real row is clipped while streaming.
    """
    sheet.freeze_panes = "A2"
    for i, width in enumerate(_RULEBOX_LIST_WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    table = _StyleTable(wb)
    _write_rulebox_header(sheet, _RULEBOX_LIST_HEADERS, table)
    plain_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=DATA_ALIGN
    )
    first = entries[0]
    first_values = first["values"]
    sample_values: list[object] = [
        _clip_list_cell(item, None, "") for item in _list_entry_meta(first)
    ] + [
        1,
        _clip_list_cell(first_values[0], None, "") if first_values else "",
    ]
    for col, cell_value in enumerate(sample_values, start=1):
        cell = sheet.cell(row=2, column=col, value=cell_value)
        cell._style = plain_style
        if isinstance(cell_value, str) and cell_value.startswith("="):
            cell.data_type = "s"
    sheet.auto_filter.ref = (
        f"A1:{get_column_letter(len(_RULEBOX_LIST_HEADERS))}"
        f"{_list_sheet_total_rows(entries) + 1}"
    )


def _prepare_rulebox_lists_sheet(
    wb: Workbook,
    result: ChannelResult,
    *,
    cfg: _ListConfig | None = None,
) -> _ListSheetPlan | None:
    """Append a ``Rulebox Lists`` placeholder for the feed's own lists.

    Only non-intermediate (export-stage) list parameters are stored in the
    per-feed workbook; intermediate-stage lists live in one shared site
    workbook instead (see :func:`_write_shared_rulebox_lists`). Nothing is
    added when the feed has no such list; the returned plan carries the
    entries whose rows are streamed into the saved workbook by
    :func:`_save_channel_workbook`.
    """
    cfg = cfg or _list_config()
    entries = _collect_rulebox_lists(result, cfg, intermediate=False)
    if not entries:
        return None
    title = _unique_sheet_name(wb, cfg.sheet_name)
    sheet = wb.create_sheet(title)
    _prepare_list_sheet(wb, sheet, entries)
    return _ListSheetPlan(title=title, entries=entries)


def _fill_rulebox_lists_sheet(
    wb: Workbook,
    sheet: Worksheet,
    entries: list[dict],
    *,
    stats: _TruncationStats | None = None,
) -> None:
    """Write header and value rows of a ``Rulebox Lists`` sheet in place.

    Used as the fallback when the streamed XML writer fails and as the
    reference layout in tests.
    """
    sheet.freeze_panes = "A2"
    for i, width in enumerate(_RULEBOX_LIST_WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    table = _StyleTable(wb)
    _write_rulebox_header(sheet, _RULEBOX_LIST_HEADERS, table)
    plain_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=DATA_ALIGN
    )
    row = 2
    for entry in entries:
        label = f"Rulebox Lists / {entry['attribute']}"
        meta = [
            _clip_list_cell(item, stats, label)
            for item in _list_entry_meta(entry)
        ]
        for index, raw_value in enumerate(entry["values"], start=1):
            value = _clip_list_cell(raw_value, stats, label)
            # Write cells by coordinate: ``sheet[row]`` / ``max_column``
            # walks every cell in the sheet, which is quadratic on 70k rows.
            row_values = meta + [index, value]
            for col, cell_value in enumerate(row_values, start=1):
                cell = sheet.cell(row=row, column=col, value=cell_value)
                cell._style = plain_style
                if (
                    isinstance(cell_value, str)
                    and cell_value.startswith("=")
                ):
                    # Keep text values as text, never as formulas.
                    cell.data_type = "s"
            row += 1
    sheet.auto_filter.ref = (
        f"A1:{get_column_letter(len(_RULEBOX_LIST_HEADERS))}{row - 1}"
    )


def _sheet_part_path(zf: zipfile.ZipFile, sheet_title: str) -> str:
    """Resolve the worksheet XML part of ``sheet_title`` in a saved xlsx."""
    workbook = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets = {rel.get("Id"): rel.get("Target") for rel in rels_root}
    for sheet in workbook.iter(_XLSX_MAIN_NS + "sheet"):
        if sheet.get("name") != sheet_title:
            continue
        target = targets.get(sheet.get(_XLSX_REL_NS + "id"))
        if not target:
            break
        target = target.lstrip("/")
        if not target.startswith("xl/"):
            target = posixpath.join("xl", target)
        return posixpath.normpath(target)
    raise ValueError(f"worksheet {sheet_title!r} not found in workbook")


def _raw_meta_cells(
    meta: Sequence[object], columns: str, sid: str
) -> list[tuple[str, str]]:
    """Split one block's metadata cells around the row number placeholder.

    Returns ``(head, tail)`` pairs so ``head + row + tail`` builds each
    cell without searching or replacing text inside the cell contents.
    """
    cells: list[tuple[str, str]] = []
    for col, item in zip(columns, meta):
        head = f'<c r="{col}'
        if isinstance(item, str):
            if item:
                tail = (
                    f'" s="{sid}" t="inlineStr"><is>'
                    f'<t xml:space="preserve">{_xml_escape(item)}</t></is></c>'
                )
            else:
                tail = f'" s="{sid}" t="inlineStr" />'
        elif item is None:
            tail = f'" s="{sid}" />'
        else:
            tail = f'" s="{sid}" t="n"><v>{item}</v></c>'
        cells.append((head, tail))
    return cells


def _write_raw_list_rows(
    stream,
    entries: Sequence[dict],
    sid: str,
    stats: _TruncationStats,
) -> None:
    """Stream ``<row>`` elements for the Rulebox Lists sheet into ``stream``.

    Cell XML mirrors openpyxl's serialisation for these cells: inline
    strings (so formula-like text stays text), numeric cells for Order and
    Index, and the shared data style id ``sid``.
    """
    columns = [
        get_column_letter(i)
        for i in range(1, len(_RULEBOX_LIST_HEADERS) + 1)
    ]
    meta_columns = "".join(columns[:-2])
    index_col = columns[-2]
    value_col = columns[-1]
    row = 2
    buffered: list[str] = []
    for entry in entries:
        label = f"Rulebox Lists / {entry['attribute']}"
        meta = [
            _clip_list_cell(item, stats, label)
            for item in _list_entry_meta(entry)
        ]
        meta_cells = _raw_meta_cells(meta, meta_columns, sid)
        for index, raw_value in enumerate(entry["values"], start=1):
            value = _clip_list_cell(raw_value, stats, label)
            row_text = str(row)
            parts = [f'<row r="{row_text}">']
            for head, tail in meta_cells:
                parts.append(f"{head}{row_text}{tail}")
            parts.append(
                f'<c r="{index_col}{row_text}" s="{sid}" t="n">'
                f"<v>{index}</v></c>"
            )
            if isinstance(value, str):
                if value:
                    parts.append(
                        f'<c r="{value_col}{row_text}" s="{sid}" '
                        f't="inlineStr"><is><t xml:space="preserve">'
                        f"{_xml_escape(value)}</t></is></c>"
                    )
                else:
                    parts.append(
                        f'<c r="{value_col}{row_text}" s="{sid}" '
                        't="inlineStr" />'
                    )
            elif value is None:
                parts.append(f'<c r="{value_col}{row_text}" s="{sid}" />')
            else:
                parts.append(
                    f'<c r="{value_col}{row_text}" s="{sid}" t="n">'
                    f"<v>{value}</v></c>"
                )
            parts.append("</row>")
            buffered.append("".join(parts))
            if len(buffered) >= _LIST_SHEET_FLUSH_ROWS:
                stream.write("".join(buffered).encode("utf-8"))
                buffered.clear()
            row += 1
    if buffered:
        stream.write("".join(buffered).encode("utf-8"))


def _write_raw_list_sheet(
    base_xlsx: bytes,
    out_path: Path,
    sheet_title: str,
    entries: list[dict],
    stats: _TruncationStats,
) -> None:
    """Stream the ``Rulebox Lists`` rows directly into a saved workbook zip.

    openpyxl writes millions of cell objects for long lists (tens of
    thousands of values per parameter), which dominates report-writing
    time. All other parts stay exactly as openpyxl produced them; only
    the list sheet's ``<sheetData>`` is regenerated here, keeping the
    header row, styles, column widths, frozen panes, autofilter and
    dimension consistent with a normally written sheet.
    """
    total_rows = _list_sheet_total_rows(entries)
    last_row = total_rows + 1
    columns = [
        get_column_letter(i)
        for i in range(1, len(_RULEBOX_LIST_HEADERS) + 1)
    ]
    try:
        with zipfile.ZipFile(BytesIO(base_xlsx)) as zin:
            part = _sheet_part_path(zin, sheet_title)
            sheet_xml = zin.read(part).decode("utf-8")
            header_match = re.search(
                r'<row r="1"[^>]*>.*?</row>', sheet_xml, re.DOTALL
            )
            sample_match = re.search(
                r'<row r="2"[^>]*>.*?</row>', sheet_xml, re.DOTALL
            )
            if header_match is None or sample_match is None:
                raise ValueError(
                    "list sheet template has no header or sample row"
                )
            style_match = re.search(
                r'<c r="A2"[^>]*\bs="(\d+)"', sample_match.group(0)
            )
            if style_match is None:
                raise ValueError("list sheet template has no data style")
            sid = style_match.group(1)
            start = sheet_xml.index("<sheetData>") + len("<sheetData>")
            end = sheet_xml.index("</sheetData>")
            prefix = sheet_xml[:start]
            suffix = sheet_xml[end:]
            prefix = re.sub(
                r'<dimension ref="[^"]*"\s*/>',
                f'<dimension ref="A1:{columns[-1]}{last_row}"/>',
                prefix,
                count=1,
            )
            header_row = header_match.group(0)
            with zipfile.ZipFile(
                out_path, "w", zipfile.ZIP_DEFLATED
            ) as zout:
                for info in zin.infolist():
                    if info.filename == part:
                        continue
                    zout.writestr(info, zin.read(info.filename))
                with zout.open(part, "w") as stream:
                    stream.write((prefix + header_row).encode("utf-8"))
                    _write_raw_list_rows(stream, entries, sid, stats)
                    stream.write(suffix.encode("utf-8"))
    except OSError as exc:
        raise ReportError(f"cannot write {out_path}: {exc}") from exc


def _write_shared_rulebox_lists(
    out_path: Path,
    entries: list[dict],
    *,
    cfg: _ListConfig | None = None,
) -> _TruncationStats:
    """Write one site's shared intermediate ``Rulebox Lists`` workbook."""
    cfg = cfg or _list_config()
    wb = Workbook()
    sheet = wb.active
    sheet.title = _list_sheet_title(cfg)
    _prepare_list_sheet(wb, sheet, entries)
    stats = _TruncationStats()
    try:
        buffer = BytesIO()
        wb.save(buffer)
        raw_stats = _TruncationStats()
        _write_raw_list_sheet(
            buffer.getvalue(), out_path, sheet.title, entries, raw_stats
        )
    except ReportError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(
            "[WARN] Failed to generate rulebox lists sheet: "
            f"{exc}; falling back to openpyxl"
        )
        _fill_rulebox_lists_sheet(wb, sheet, entries, stats=stats)
        try:
            wb.save(out_path)
        except OSError as save_exc:
            raise ReportError(
                f"cannot write {out_path}: {save_exc}"
            ) from save_exc
        return stats
    stats.merge(raw_stats)
    return stats


def _write_shared_lists_task(
    task: tuple[Path, list[dict], _ListConfig],
) -> tuple[str, _TruncationStats]:
    out_path, entries, cfg = task
    stats = _write_shared_rulebox_lists(out_path, entries, cfg=cfg)
    return str(out_path), stats


def _write_shared_rulebox_lists_files(
    shared: list[tuple[Path, list[dict]]],
    *,
    workers: int | None = None,
    cfg: _ListConfig | None = None,
) -> list[tuple[Path, _TruncationStats]]:
    """Write the per-site shared intermediate list workbooks."""
    if not shared:
        return []
    cfg = cfg or _list_config()
    count = _resolve_write_workers(workers, len(shared))
    outcomes: list[tuple[Path, _TruncationStats] | None] = [None] * len(shared)
    if count <= 1:
        for index, (out_path, entries) in enumerate(shared):
            outcomes[index] = (
                out_path,
                _write_shared_rulebox_lists(out_path, entries, cfg=cfg),
            )
        return [outcome for outcome in outcomes if outcome is not None]
    context = multiprocessing.get_context("spawn")
    completed: set[int] = set()
    try:
        with ProcessPoolExecutor(
            max_workers=count, mp_context=context
        ) as executor:
            pending = {
                executor.submit(
                    _write_shared_lists_task, (out_path, entries, cfg)
                ): index
                for index, (out_path, entries) in enumerate(shared)
            }
            for future, index in pending.items():
                _path, stats = future.result()
                outcomes[index] = (shared[index][0], stats)
                completed.add(index)
    except ReportError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(
            "[WARN] parallel shared list writing failed "
            f"({type(exc).__name__}: {exc}); falling back to serial"
        )
        for index, (out_path, entries) in enumerate(shared):
            if index in completed:
                continue
            outcomes[index] = (
                out_path,
                _write_shared_rulebox_lists(out_path, entries, cfg=cfg),
            )
    return [outcome for outcome in outcomes if outcome is not None]


@dataclass
class _SharedListPlan:
    """One site's planned shared intermediate ``Rulebox Lists`` workbook."""

    site_key: tuple[Path, str]
    path: Path
    entries: list[dict]


def _plan_shared_rulebox_lists(
    directory: Path,
    written_results: list[ChannelResult],
    site_targets: dict[tuple[Path, str], tuple[Path, str, str]],
    used_filenames: dict[Path, set[str]],
    timestamp: str,
    *,
    group_by_site: bool,
    cfg: _ListConfig,
) -> list[_SharedListPlan]:
    """Collect intermediate list entries per site and reserve paths.

    Intermediate-stage ruleboxes are site-level, so feeds of one site
    share a single workbook instead of repeating the same rows in every
    feed workbook. Identical usages (same list ref and metadata) are kept
    once per site; entries stay in first-seen order. Planning runs before
    channel reports are written so compact list previews can name the
    shared file; the caller only writes plans of sites that still have a
    written feed after cancellation.
    """
    groups: dict[tuple[Path, str], list[dict]] = {}
    seen: dict[tuple[Path, str], set[tuple]] = {}
    values_by_ref: dict[str, list[str]] = {}
    for result in written_results:
        sel = result.selection
        raw_project = sel.project_name or "unknown_project"
        project_dir = directory / _sanitize_filename(
            raw_project, "unknown_project"
        )
        site_key = (project_dir, sel.site_id or sel.site_name or "")
        if site_key not in site_targets:
            continue
        entries = _collect_rulebox_lists(
            result,
            cfg,
            intermediate=True,
            seen=seen.setdefault(site_key, set()),
            values_by_ref=values_by_ref,
        )
        if entries:
            groups.setdefault(site_key, []).extend(entries)
    shared: list[_SharedListPlan] = []
    lists_base = _sanitize_filename(cfg.sheet_name, "Rulebox Lists")
    for site_key, entries in groups.items():
        target_dir, site_name, site_id = site_targets[site_key]
        used = used_filenames.setdefault(target_dir, set())
        if group_by_site:
            base = lists_base
            fallback = "shared"
        else:
            site_base = _sanitize_filename(
                site_name or site_id or "unknown_site",
                site_id or "unknown_site",
            )
            base = f"{site_base}__{lists_base}"
            fallback = site_id or "site"
        unique = _unique_filename(base, fallback, used)
        shared.append(
            _SharedListPlan(
                site_key=site_key,
                path=target_dir / f"{unique}__{timestamp}.xlsx",
                entries=entries,
            )
        )
    return shared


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


def _write_ruleboxes_sheet(
    wb: Workbook,
    result: ChannelResult,
    ruleboxes,
    *,
    stats: _TruncationStats | None = None,
    targets: _ListTargets | None = None,
) -> None:
    """Append a Ruleboxes sheet: one row per applied rulebox card."""
    title = _unique_sheet_name(wb, RULEBOX_SHEET_NAME)
    sheet = wb.create_sheet(title)
    sheet.freeze_panes = "A2"

    cfg = _list_config()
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
        title_text, description, detailed_text = _rulebox_display(
            box, cfg=cfg, targets=targets
        )
        values = _rulebox_values(
            box, row_ref, title_text, description, detailed_text
        )
        _write_rulebox_row(
            sheet,
            row,
            values,
            style_table=table,
            stats=stats,
            label=f"{_STAGE_LABELS.get(stage, stage)} / {attr}",
        )
        sheet.row_dimensions[row].height = _rulebox_row_height(
            title_text, description, detailed_text
        )
        row += 1

    if row > 2:
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(RULEBOX_HEADERS))}{row - 1}"
        )


def _write_rulebox_summary(
    directory: Path,
    results: list[ChannelResult],
    timestamp: str,
    *,
    shared_files: dict[tuple[Path, str], str] | None = None,
) -> tuple[Path | None, _TruncationStats]:
    """Write one flat Ruleboxes sheet across channels; None when no boxes.

    Uses openpyxl's write-only workbook so rows stream to disk instead of
    the whole cross-channel sheet (tens of thousands of rows, 20 columns)
    being built in memory first. Also returns truncation stats for the
    summary workbook.
    """
    stats = _TruncationStats()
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
        return None, stats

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
    warning_plain_style = table.array(
        font=CONNECTION_WARNING_FONT,
        fill=CONNECTION_WARNING_FILL,
        border=CELL_BORDER,
        alignment=DATA_ALIGN,
    )
    warning_wrap_style = table.array(
        font=CONNECTION_WARNING_FONT,
        fill=CONNECTION_WARNING_FILL,
        border=CELL_BORDER,
        alignment=_RULEBOX_TEXT_ALIGN,
    )

    row = 2
    cfg = _list_config()
    for result, positions, boxes in entries:
        sel = result.selection
        shared_file = (shared_files or {}).get(
            _site_key_for(directory, sel), ""
        )
        targets = _ListTargets(
            shared_file=shared_file, export_sheet=cfg.sheet_name
        )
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
            label = f"{_STAGE_LABELS.get(stage, stage)} / {attr}"
            pos = positions.get((stage, attr.lower()))
            row_ref = pos + 3 if pos is not None else ""
            title_text, description, detailed_text = _rulebox_display(
                box, cfg=cfg, targets=targets
            )
            values = ident + _rulebox_values(
                box, row_ref, title_text, description, detailed_text
            )
            cells = []
            for col, value in enumerate(values, start=1):
                safe_value, omitted = _clip_excel_text(value)
                if omitted:
                    stats.add(omitted, label)
                cell = WriteOnlyCell(sheet, value=safe_value)
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    # Keep text values as text, never as formulas.
                    cell.data_type = "s"
                is_wrap = col in _RULEBOX_SUMMARY_WRAP_COLS
                if omitted:
                    cell._style = (
                        warning_wrap_style if is_wrap else warning_plain_style
                    )
                else:
                    cell._style = wrap_style if is_wrap else plain_style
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
    return out_path, stats


def _write_rulebox_row(
    sheet: Worksheet,
    row: int,
    values: list,
    wrap_cols: frozenset[int] = _RULEBOX_WRAP_COLS,
    style_table: _StyleTable | None = None,
    stats: _TruncationStats | None = None,
    label: str = "",
) -> None:
    table = style_table or _StyleTable(sheet.parent)
    plain_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=DATA_ALIGN
    )
    wrap_style = table.array(
        font=DATA_FONT, border=CELL_BORDER, alignment=_RULEBOX_TEXT_ALIGN
    )
    warning_plain_style = table.array(
        font=CONNECTION_WARNING_FONT,
        fill=CONNECTION_WARNING_FILL,
        border=CELL_BORDER,
        alignment=DATA_ALIGN,
    )
    warning_wrap_style = table.array(
        font=CONNECTION_WARNING_FONT,
        fill=CONNECTION_WARNING_FILL,
        border=CELL_BORDER,
        alignment=_RULEBOX_TEXT_ALIGN,
    )
    for col, value in enumerate(values, start=1):
        safe_value, omitted = _clip_excel_text(value)
        if omitted and stats is not None:
            stats.add(omitted, label)
        cell = sheet.cell(row=row, column=col, value=safe_value)
        if isinstance(cell.value, str) and cell.value.startswith("="):
            # Keep text values as text, never as formulas.
            cell.data_type = "s"
        is_wrap = col in wrap_cols
        if omitted:
            cell._style = (
                warning_wrap_style if is_wrap else warning_plain_style
            )
        else:
            cell._style = wrap_style if is_wrap else plain_style


def _truncation_header(
    total: int,
    kept: int,
    omitted: int,
    titles: Sequence[str] = (),
) -> str:
    """English first-line warning prepended to clipped cells."""
    base = (
        f"⚠ TRUNCATED: Excel cell limit is {_EXCEL_CELL_MAX:,} chars; "
        f"original {total:,} chars, showing {kept:,}, omitted {omitted:,}."
    )
    titles = [str(title) for title in titles if str(title)]
    if not titles:
        return base
    prefix = " Ruleboxes in this cell: "
    budget = _TRUNCATION_HEADER_MAX - len(base) - len(prefix)
    if budget <= 0:
        return base
    chosen: list[str] = []
    used = 0
    for index, title in enumerate(titles):
        remaining = len(titles) - index - 1
        sep = " | " if chosen else ""
        suffix = (
            f" | ... (+{remaining} more; see Ruleboxes sheet)"
            if remaining
            else ""
        )
        piece = sep + title
        if used + len(piece) + len(suffix) > budget:
            if not chosen:
                return base + prefix + "see Ruleboxes sheet."
            chosen.append(
                f"... (+{len(titles) - index} more; see Ruleboxes sheet)"
            )
            break
        chosen.append(title)
        used += len(piece)
    return base + prefix + " | ".join(chosen)


def _clip_excel_text(
    value, *, title_index: Sequence[str] = ()
) -> tuple[object, int]:
    """Return ``(cell_value, omitted_chars)`` capped at Excel's cell limit.

    Text that fits is returned unchanged (apart from illegal control
    characters) with ``omitted_chars == 0``. Longer text gets an English
    warning line first (plus optional rulebox title index), keeps as much
    of the head as fits, and ends with the historical truncation marker.
    """
    if value is None or not isinstance(value, str):
        return value, 0
    text = _ILLEGAL_XLSX_CHARS_RE.sub("", value)
    total = len(text)
    if total <= _EXCEL_CELL_MAX:
        return text, 0
    keep = max(0, _EXCEL_CELL_MAX - _CLIP_MARKER_RESERVE)
    header = ""
    tail = ""
    omitted = total - keep
    for _ in range(8):
        header = _truncation_header(total, keep, omitted, title_index)
        tail = f"\n… [truncated {omitted} chars]"
        overflow = len(header) + 1 + keep + len(tail) - _EXCEL_CELL_MAX
        if overflow <= 0:
            break
        keep = max(0, keep - overflow)
        omitted = total - keep
    clipped = f"{header}\n{text[:keep]}{tail}"
    if len(clipped) > _EXCEL_CELL_MAX:
        # Defensive guard: the header is bounded, so this should not trigger.
        keep = max(0, keep - (len(clipped) - _EXCEL_CELL_MAX))
        omitted = total - keep
        header = _truncation_header(total, keep, omitted, title_index)
        tail = f"\n… [truncated {omitted} chars]"
        clipped = f"{header}\n{text[:keep]}{tail}"
    return clipped, omitted


def _excel_safe(value) -> object:
    return _clip_excel_text(value)[0]


def _emit_truncation_warnings(
    tasks: list[tuple[Path, ChannelResult]],
    channel_stats: list[_TruncationStats],
    summary_stats: _TruncationStats,
    on_warning: Callable[[str], None] | None,
    shared_stats: Sequence[tuple[Path, _TruncationStats]] = (),
) -> None:
    """Print and forward ``[WARN]`` lines about clipped cells."""
    messages: list[str] = []
    affected_reports = 0
    total_cells = 0
    max_omitted = 0
    for (_out_path, result), stats in zip(tasks, channel_stats):
        total_cells += stats.cells
        max_omitted = max(max_omitted, stats.max_omitted)
        if not stats.cells:
            continue
        affected_reports += 1
        sel = result.selection
        detail = f"max {stats.max_omitted:,} chars omitted"
        if stats.worst_label:
            detail += f" at {stats.worst_label}"
        messages.append(
            f"[WARN] Report {sel.channel_name} ({sel.channel_id}): "
            f"{stats.cells} cell(s) truncated at Excel's "
            f"{_EXCEL_CELL_MAX:,}-char limit ({detail}); "
            "truncated cells are highlighted."
        )
    shared_affected = 0
    for path, stats in shared_stats:
        total_cells += stats.cells
        max_omitted = max(max_omitted, stats.max_omitted)
        if not stats.cells:
            continue
        shared_affected += 1
        detail = f"max {stats.max_omitted:,} chars omitted"
        if stats.worst_label:
            detail += f" at {stats.worst_label}"
        messages.append(
            f"[WARN] Shared Rulebox Lists ({path.name}): {stats.cells} "
            f"cell(s) truncated at Excel's {_EXCEL_CELL_MAX:,}-char limit "
            f"({detail}); truncated cells are highlighted."
        )
    if summary_stats.cells:
        total_cells += summary_stats.cells
        max_omitted = max(max_omitted, summary_stats.max_omitted)
        detail = f"max {summary_stats.max_omitted:,} chars omitted"
        if summary_stats.worst_label:
            detail += f" at {summary_stats.worst_label}"
        messages.append(
            f"[WARN] Ruleboxes_summary: {summary_stats.cells} cell(s) "
            f"truncated at Excel's {_EXCEL_CELL_MAX:,}-char limit ({detail}); "
            "truncated cells are highlighted."
        )
    if total_cells:
        parts: list[str] = []
        if affected_reports:
            parts.append(
                f"{affected_reports} of {len(tasks)} channel report(s)"
            )
        if shared_affected:
            parts.append("the shared Rulebox Lists workbook(s)")
        if summary_stats.cells:
            parts.append("the Ruleboxes summary")
        messages.append(
            f"[WARN] Report truncation summary: {total_cells} cell(s) "
            f"truncated at Excel's {_EXCEL_CELL_MAX:,}-char limit in "
            f"{' and '.join(parts)}; max {max_omitted:,} chars omitted."
        )
    for message in messages:
        print(message)
        if on_warning is not None:
            try:
                on_warning(message)
            except Exception:  # noqa: BLE001
                pass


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


def _rulebox_detail_entry(
    box,
    number: int = 0,
    *,
    cfg: _ListConfig | None = None,
    targets: _ListTargets | None = None,
) -> str:
    """Detailed text for one first-sheet rulebox cell entry.

    Mirrors the overview rule text (attInvestigator) when several boxes
    share one column: entries are numbered (`1.Title`), and paused boxes
    carry the `(🚫Paused)` marker on their title line. The Ruleboxes sheet
    keeps its separate Order/Status columns and plain detailed text.
    """
    title_text = _rulebox_title(box)
    params_text = _format_rulebox_params(box, cfg=cfg, targets=targets)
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


def _group_ruleboxes(ruleboxes) -> dict[tuple[str, str], list]:
    grouped: dict[tuple[str, str], list] = {}
    for box in ruleboxes or ():
        stage = str(getattr(box, "stage", "") or "")
        attr = str(getattr(box, "attribute", "") or "").strip().lower()
        if not stage or not attr:
            continue
        grouped.setdefault((stage, attr), []).append(box)
    return grouped


def _rulebox_detail_map(
    ruleboxes,
    *,
    cfg: _ListConfig | None = None,
    targets: _ListTargets | None = None,
) -> dict[tuple[str, str], str]:
    """Map (stage, attribute-lower) to detailed text for first-sheet cells."""
    result: dict[tuple[str, str], str] = {}
    for key, boxes in _group_ruleboxes(ruleboxes).items():
        # Number only when the column has several boxes, like the original
        # attInvestigator summary text; a single box stays unnumbered.
        numbered = len(boxes) > 1
        parts = []
        for index, box in enumerate(boxes, start=1):
            detail = _rulebox_detail_entry(
                box,
                index if numbered else 0,
                cfg=cfg,
                targets=targets,
            )
            if detail:
                parts.append(detail)
        if parts:
            result[key] = "\n\n".join(parts)
    return result


def _rulebox_title_index(ruleboxes) -> dict[tuple[str, str], list[str]]:
    """Numbered titles of multi-rulebox cells for the truncation header.

    Mirrors the title lines produced by :func:`_rulebox_detail_entry` so
    that every rulebox title stays visible in a clipped main-sheet cell
    even when an earlier entry's parameters consume the character budget.
    """
    result: dict[tuple[str, str], list[str]] = {}
    for key, boxes in _group_ruleboxes(ruleboxes).items():
        if len(boxes) <= 1:
            continue
        titles: list[str] = []
        for index, box in enumerate(boxes, start=1):
            title = _rulebox_title(box) or "(untitled)"
            if getattr(box, "paused", False):
                title = f"{title}(🚫Paused)"
            titles.append(f"{index}.{title}")
        result[key] = titles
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


def _write_channel_block(
    sheet: Worksheet,
    row: int,
    result: ChannelResult,
    *,
    stats: _TruncationStats | None = None,
    targets: _ListTargets | None = None,
) -> int:
    """Write one channel block; return the row index after the block."""
    sel = result.selection
    header = HEADER_6 if result.has_export else HEADER_4
    last_col = len(header)
    ruleboxes = getattr(result, "ruleboxes", None)
    detail_map = _rulebox_detail_map(
        ruleboxes, cfg=_list_config(), targets=targets
    )
    title_map = _rulebox_title_index(ruleboxes)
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
        detail_titles: dict[int, list[str]] = {}
        detail_labels: dict[int, str] = {}
        for attr_index, stage, attr_column in (
            (1, "intermediate", 2),
            (3, "export", 4),
        ):
            if attr_column >= len(attr_row):
                continue
            attr_key = str(attr_row[attr_column] or "").strip().lower()
            if not attr_key:
                continue
            key = (stage, attr_key)
            detail = detail_map.get(key)
            if detail:
                detailed_by_attr[attr_index] = detail
                titles = title_map.get(key)
                if titles:
                    detail_titles[attr_index] = titles
                detail_labels[attr_index] = (
                    f"{_STAGE_LABELS.get(stage, stage)} / "
                    f"{str(attr_row[attr_column] or '').strip()}"
                )

        # Build output cells: insert Import Connection right after Import
        # (before Rule) and Export Connection right after Intermediate
        # (before Export Rule) on 6-column layouts.
        cells: list[tuple[object, str, str, int | None, bool]] = []
        for attr_index, value in enumerate(attr_row):
            if attr_index == 1:
                cells.append((imp_status, "connection", imp_status, None, False))
            if attr_index == 3 and result.has_export:
                cells.append((exp_status, "connection", exp_status, None, False))
            if attr_index in detailed_by_attr:
                detail_value, omitted = _clip_excel_text(
                    detailed_by_attr[attr_index],
                    title_index=detail_titles.get(attr_index, ()),
                )
                if omitted and stats is not None:
                    stats.add(omitted, detail_labels.get(attr_index, ""))
                cells.append(
                    (
                        detail_value,
                        "detail",
                        "",
                        attr_index,
                        omitted > 0,
                    )
                )
            else:
                cell_value = None if value in ("", " ") else value
                cells.append((cell_value, "data", "", attr_index, False))

        detail_lines: list[int] = []
        for col, (value, kind, state, origin, truncated) in enumerate(
            cells, start=1
        ):
            cell = sheet.cell(row=row, column=col, value=value)
            is_detail = kind == "detail"
            if is_detail:
                if isinstance(value, str) and value.startswith("="):
                    # Keep text values as text, never as formulas.
                    cell.data_type = "s"
                if isinstance(value, str):
                    detail_lines.append(_estimate_lines(value, 34))

            if truncated:
                fill, font = CONNECTION_WARNING_FILL, CONNECTION_WARNING_FONT
            elif is_twig_row:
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
