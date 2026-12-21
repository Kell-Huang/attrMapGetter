from __future__ import annotations

import multiprocessing
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from typing import Callable

from . import fetcher, parser, reporter, rulebox, twig
from .models import (
    CANCELLED_ERROR,
    ChannelResult,
    PipelineOptions,
    Selection,
    default_auth_file,
)

STAGE_FETCHING = "fetching"
STAGE_PARSING = "parsing"
STAGE_WRITING = "writing"
STAGE_DONE = "done"

# Parsing a channel page is CPU-bound (and holds the GIL), so pages are
# parsed in a process pool. Automatic mode caps workers to leave cores for
# the rest of the machine; fewer than PARALLEL_PARSE_MIN_TASKS pages are
# parsed in-process because spawning workers costs more than it saves.
MAX_AUTO_PARSE_WORKERS = 6
PARALLEL_PARSE_MIN_TASKS = 3

StageFn = Callable[[str], None]
ProgressFn = Callable[[int, int, Selection, str], None]
ResultFn = Callable[[ChannelResult], None]
# (done_feeds, total_feeds, done_requests, total_requests, message)
RuleboxProgressFn = Callable[[int, int, int, int, str], None]
WarningFn = Callable[[str], None]


class PipelineError(Exception):
    """Raised when the pipeline aborts before producing reports."""


def run(
    selections: list[Selection],
    opts: PipelineOptions,
    *,
    on_stage: StageFn | None = None,
    on_progress: ProgressFn | None = None,
    on_result: ResultFn | None = None,
    on_rulebox_progress: RuleboxProgressFn | None = None,
    on_warning: WarningFn | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[ChannelResult], list[Path]]:
    """
    Execute the full pipeline.

    Returns (results, report_paths):
      * results       -- one ChannelResult per Selection, in input order
      * report_paths  -- list of .xlsx paths: per-channel reports in
                         project/site subfolders (project-only subfolders
                         when opts.group_by_site is False), then any
                         shared intermediate Rulebox Lists workbooks (one
                         per site that has long intermediate lists), then
                         the cross-channel Ruleboxes summary workbook at
                         the reports root when at least one rulebox was
                         retrieved; empty when nothing was written (no
                         successful results, or an empty run).
                         _errors.xlsx is not included; locate it via
                         opts.report_dir.

    Raises PipelineError only when the pipeline cannot start (for
    example pu_auth.json missing, duplicate channel ids, output
    directory not creatable) or when report writing fails. Per-channel
    failures are captured in ChannelResult.error.
    """
    if not selections:
        if on_stage:
            on_stage(STAGE_DONE)
        return [], []

    try:
        opts.out_dir.mkdir(parents=True, exist_ok=True)
        opts.html_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PipelineError(
            f"cannot create output directory {opts.out_dir}: {exc}"
        ) from exc

    results_by_cid = _build_results(selections)

    # -- fetch -----------------------------------------------------------
    if on_stage:
        on_stage(STAGE_FETCHING)
    _run_fetch(selections, opts, results_by_cid, on_progress, cancel_event)

    # -- parse -----------------------------------------------------------
    if on_stage:
        on_stage(STAGE_PARSING)
    _run_parse(selections, results_by_cid, opts, on_result, cancel_event)

    # -- twig enrichment -------------------------------------------------
    # Additive: appends rows for Text Template references. Runs inside the
    # parsing stage so the set of stage names the UI knows stays unchanged.
    if opts.twig_enabled:
        _run_twig(selections, results_by_cid, opts, cancel_event)

    # -- rulebox details -------------------------------------------------
    # Additive sheet in the channel report; also inside the parsing stage.
    if opts.rulebox_stages:
        _run_rulebox(
            selections,
            results_by_cid,
            opts,
            cancel_event,
            on_rulebox_progress,
        )

    # -- write -----------------------------------------------------------
    if on_stage:
        on_stage(STAGE_WRITING)

    ordered = [results_by_cid[sel.channel_id] for sel in selections]
    try:
        report_paths = reporter.write_reports(
            ordered,
            opts.report_dir,
            group_by_site=opts.group_by_site,
            on_warning=on_warning,
            on_progress=on_progress,
            cancel_event=cancel_event,
            site_rule_mapping_only=opts.site_rule_mapping_only,
            rulebox_attrs=opts.rulebox_attrs,
            rulebox_attr_match=opts.rulebox_attr_match,
        )
    except reporter.ReportError as exc:
        raise PipelineError(f"report write failed: {exc}") from exc

    if on_stage:
        on_stage(STAGE_DONE)

    return ordered, report_paths


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _build_results(
    selections: list[Selection],
) -> dict[str, ChannelResult]:
    """
    One ChannelResult per Selection, keyed by channel_id.

    fetch_many enforces unique channel ids, so the dict cannot silently
    collapse two selections into one entry here.
    """
    return {sel.channel_id: ChannelResult(selection=sel) for sel in selections}


def _run_fetch(
    selections: list[Selection],
    opts: PipelineOptions,
    results_by_cid: dict[str, ChannelResult],
    on_progress: ProgressFn | None,
    cancel_event: threading.Event | None,
) -> None:
    """
    Call fetcher.fetch_many and copy its outcome into each ChannelResult.

    A fetcher.FetchError raised here means the fetch stage could not
    even start (missing pu_auth.json, duplicate channel ids, ...); it is
    re-raised as PipelineError. Per-channel failures are stored in
    ChannelResult.error instead.
    """
    try:
        outcome = fetcher.fetch_many(
            selections,
            opts,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )
    except fetcher.FetchError as exc:
        raise PipelineError(f"fetch setup failed: {exc}") from exc

    for sel in selections:
        res = results_by_cid[sel.channel_id]
        value = outcome.get(sel.channel_id)
        if isinstance(value, Path):
            res.html_path = value
        elif value is None:
            res.error = "ERROR: internal: no fetch outcome"
        else:
            # fetcher already returns strings prefixed with "ERROR: ".
            res.error = str(value)


def _run_parse(
    selections: list[Selection],
    results_by_cid: dict[str, ChannelResult],
    opts: PipelineOptions,
    on_result: ResultFn | None,
    cancel_event: threading.Event | None,
) -> None:
    """
    Parse each fetched HTML and call on_result exactly once per selection.

    A channel already marked as failed (fetch error or cancelled) is
    reported through on_result without re-parsing. Cancellation is checked
    before each parse; a cancelled channel is marked with
    error='ERROR: cancelled' (same string fetcher uses). With three or more
    pages to parse, pages are parsed in a spawn process pool (automatic
    worker count capped at MAX_AUTO_PARSE_WORKERS, or opts.parse_workers);
    if the pool cannot start, parsing falls back to serial.
    """
    tasks: list[ChannelResult] = []
    for sel in selections:
        res = results_by_cid[sel.channel_id]

        if res.error is not None:
            if on_result:
                on_result(res)
            continue

        if _is_cancelled(cancel_event):
            res.error = CANCELLED_ERROR
            if on_result:
                on_result(res)
            continue

        if res.html_path is None:
            res.error = "ERROR: internal: no HTML produced"
            if on_result:
                on_result(res)
            continue

        tasks.append(res)

    if not tasks:
        return

    workers = _resolve_parse_workers(opts.parse_workers, len(tasks))
    if workers <= 1 or len(tasks) < PARALLEL_PARSE_MIN_TASKS:
        for res in tasks:
            if _is_cancelled(cancel_event):
                res.error = CANCELLED_ERROR
            else:
                _parse_into_result(res)
            if on_result:
                on_result(res)
        return

    # Spawn explicitly: the pipeline runs inside a Qt worker thread, and
    # forking a multithreaded process is unsafe (and spawn is the Windows
    # default anyway).
    context = multiprocessing.get_context("spawn")
    finished: set[int] = set()
    next_index = 0
    try:
        with ProcessPoolExecutor(
            max_workers=workers, mp_context=context
        ) as executor:
            pending: dict[object, int] = {}

            def submit_next() -> None:
                nonlocal next_index
                while (
                    len(pending) < workers
                    and next_index < len(tasks)
                    and not _is_cancelled(cancel_event)
                ):
                    res = tasks[next_index]
                    future = executor.submit(
                        _parse_channel_task, str(res.html_path)
                    )
                    pending[future] = next_index
                    next_index += 1

            submit_next()
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    index = pending.pop(future)
                    res = tasks[index]
                    rows, has_export, connections, error = future.result()
                    if error is not None:
                        res.error = error
                    else:
                        res.rows = rows
                        res.has_export = has_export
                        res.connections = connections
                    finished.add(index)
                    if on_result:
                        on_result(res)
                submit_next()

        # Pages not submitted because cancellation was requested are
        # reported as cancelled without parsing.
        for index in range(next_index, len(tasks)):
            if index in finished:
                continue
            res = tasks[index]
            if _is_cancelled(cancel_event):
                res.error = CANCELLED_ERROR
            else:  # defensive: should have been submitted by the pool
                _parse_into_result(res)
            finished.add(index)
            if on_result:
                on_result(res)
    except Exception as exc:  # noqa: BLE001
        print(
            "[WARN] parallel parsing failed "
            f"({type(exc).__name__}: {exc}); falling back to serial"
        )
        for index, res in enumerate(tasks):
            if index in finished:
                continue
            if _is_cancelled(cancel_event):
                res.error = CANCELLED_ERROR
            else:
                _parse_into_result(res)
            finished.add(index)
            if on_result:
                on_result(res)


def _parse_channel_task(
    html_path: str,
) -> tuple[list[list[str]] | None, bool, object, str | None]:
    """Process-pool worker: parse one cached HTML file, returning errors."""
    try:
        page = parser.parse_page(Path(html_path))
    except parser.ParseError as exc:
        return None, False, None, f"ERROR: parse failed: {exc}"
    except Exception as exc:  # noqa: BLE001
        return None, False, None, f"ERROR: parse failed: {type(exc).__name__}: {exc}"
    return page.rows, page.has_export, page.connections, None


def _parse_into_result(res: ChannelResult) -> None:
    """Parse res.html_path into res in-process (serial / fallback path)."""
    try:
        page = parser.parse_page(res.html_path)
        res.rows = page.rows
        res.has_export = page.has_export
        res.connections = page.connections
    except parser.ParseError as exc:
        res.error = f"ERROR: parse failed: {exc}"
    except Exception as exc:  # noqa: BLE001
        res.error = f"ERROR: parse failed: {type(exc).__name__}: {exc}"


def _resolve_parse_workers(requested: int, task_count: int) -> int:
    if task_count <= 1:
        return 1
    try:
        requested = int(requested)
    except (TypeError, ValueError):
        requested = 0
    if requested <= 0:
        requested = min(
            os.cpu_count() or 1,
            MAX_AUTO_PARSE_WORKERS,
            task_count,
        )
    return max(1, min(requested, task_count))


def _run_twig(
    selections: list[Selection],
    results_by_cid: dict[str, ChannelResult],
    opts: PipelineOptions,
    cancel_event: threading.Event | None,
) -> None:
    """
    Resolve Text Template Twig references and append the missing rows.

    Purely additive: a channel that fails here keeps the rows produced by
    the parser, so report generation is unaffected. All channels are
    planned first and their missing focus pages are fetched in one batch.
    """
    if _is_cancelled(cancel_event):
        return
    runnable: list[ChannelResult] = []
    for sel in selections:
        res = results_by_cid[sel.channel_id]
        if res.error is not None or not res.rows:
            continue
        runnable.append(res)
    if not runnable:
        return

    twig.apply_many(
        runnable,
        opts,
        default_auth_file(),
        cancel_event=cancel_event,
    )


def _run_rulebox(
    selections: list[Selection],
    results_by_cid: dict[str, ChannelResult],
    opts: PipelineOptions,
    cancel_event: threading.Event | None,
    on_rulebox_progress: RuleboxProgressFn | None = None,
) -> None:
    """
    Retrieve applied rulebox details for successful channels in one batch.

    ``rulebox.apply_many`` plans all export requests (per channel) and all
    intermediate requests (deduplicated per site across channels), then
    fetches them through the shared focus request gate. Additive: failures
    are logged inside rulebox and the channel report is still written
    without the extra sheet.
    """
    auth_file = default_auth_file()
    runnable: list[ChannelResult] = []
    for sel in selections:
        if _is_cancelled(cancel_event):
            return
        res = results_by_cid[sel.channel_id]
        if res.error is not None or not res.rows:
            continue
        runnable.append(res)
    if not runnable:
        return

    rulebox.apply_many(
        runnable,
        opts,
        auth_file,
        cancel_event=cancel_event,
        progress=on_rulebox_progress,
    )


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()