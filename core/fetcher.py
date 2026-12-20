"""Fetch dataflow overview HTML with plain HTTP requests (no browser)."""

from __future__ import annotations

import os
import queue
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

import requests

from .focus import FocusError, SessionFactory
from .http_retry import RequestCancelled, request_with_retry
from .models import (
    CANCELLED_ERROR,
    PipelineOptions,
    Selection,
    default_auth_file,
)
from .settings import on_reload, section

_hosts = section("hosts")
_http = section("http")
_validation = section("validation")

# Only the import + intermediate sections are mandatory. Channels without an
# export column section are valid 4-column dataflows (export is optional).
MARKERS = tuple(_validation["page_markers"])

AUTH_HOST = str(_hosts["auth_host"])

# Control concurrency (keep the load low on Productsup).
MAX_CONCURRENT_WORKERS = int(_http["overview_workers"])

_delay_fallback = float(_http.get("overview_request_delay", 1.0))
REQUEST_DELAY_MIN = float(
    _http.get("overview_request_delay_min", _delay_fallback)
)
REQUEST_DELAY_MAX = max(
    REQUEST_DELAY_MIN,
    float(_http.get("overview_request_delay_max", _delay_fallback)),
)
REQUEST_TIMEOUT = float(_http["request_timeout"])


def _refresh_from_settings() -> None:
    """Re-derive fetch tunables after ``settings.reload_settings``."""
    global _hosts, _http, _validation, MARKERS, AUTH_HOST
    global MAX_CONCURRENT_WORKERS, _delay_fallback
    global REQUEST_DELAY_MIN, REQUEST_DELAY_MAX, REQUEST_TIMEOUT
    _hosts = section("hosts")
    _http = section("http")
    _validation = section("validation")
    markers = _validation.get("page_markers")
    if markers is not None:
        MARKERS = tuple(markers)
    AUTH_HOST = str(_hosts.get("auth_host", AUTH_HOST))
    MAX_CONCURRENT_WORKERS = int(
        _http.get("overview_workers", MAX_CONCURRENT_WORKERS)
    )
    _delay_fallback = float(
        _http.get("overview_request_delay", _delay_fallback)
    )
    REQUEST_DELAY_MIN = float(
        _http.get("overview_request_delay_min", _delay_fallback)
    )
    REQUEST_DELAY_MAX = max(
        REQUEST_DELAY_MIN,
        float(_http.get("overview_request_delay_max", _delay_fallback)),
    )
    REQUEST_TIMEOUT = float(_http.get("request_timeout", REQUEST_TIMEOUT))


on_reload(_refresh_from_settings)


def _overview_request_delay() -> float:
    """Randomized pause before an overview request (avoids fixed cadence)."""
    if REQUEST_DELAY_MAX > REQUEST_DELAY_MIN:
        return random.uniform(REQUEST_DELAY_MIN, REQUEST_DELAY_MAX)
    return REQUEST_DELAY_MIN


class FetchError(Exception):
    """Raised when a dataflow HTML cannot be retrieved."""


# Signature: (done, total, selection, status)
#   status in {"cached", "ok", "failed", "cancelled"}
ProgressFn = Callable[[int, int, Selection, str], None]


def html_path_for(opts: PipelineOptions, channel_id: str) -> Path:
    """Where the slimedit HTML for a channel is stored."""
    return opts.html_dir / f"slimedit_{channel_id}.txt"


# ---------------------------------------------------------------------------
# URL + single fetch
# ---------------------------------------------------------------------------


def overview_url(sel: Selection) -> str:
    """
    Build the overview URL for a selection from its dataflow_url host.

    The overview route serves the same HTML the browser used to read from
    the dataflow iframe, without rendering or launching a browser.
    """
    if not sel.site_id:
        raise FetchError("selection has empty site_id")
    if not sel.channel_id:
        raise FetchError("selection has empty channel_id")
    if not sel.dataflow_url:
        raise FetchError("selection has empty dataflow_url")

    parts = urlsplit(sel.dataflow_url)
    if not parts.scheme or not parts.netloc:
        raise FetchError(f"invalid dataflow_url: {sel.dataflow_url!r}")
    base = f"{parts.scheme}://{parts.netloc}"
    return (
        f"{base}/index/overview/site/{quote(str(sel.site_id), safe='')}"
        f"/channel/{quote(str(sel.channel_id), safe='')}"
    )


def _fetch_one(
    factory: SessionFactory,
    sel: Selection,
    out_file: Path,
    *,
    max_retries: int = 0,
    retry_backoff: float = 0.0,
    cancel_event: threading.Event | None = None,
) -> Path:
    """
    Fetch one channel's overview page and atomically write its HTML.

    Uses the shared retry helper (so 429/5xx honour Retry-After and
    retryable statuses are handled consistently) and validates the response
    before writing, so a truncated or login page never replaces a good
    cache file.
    """
    if _is_cancelled(cancel_event):
        raise FetchError("cancelled before request")

    url = overview_url(sel)
    _sleep_interruptibly(_overview_request_delay(), cancel_event)
    if _is_cancelled(cancel_event):
        raise FetchError("cancelled before request")

    try:
        resp = request_with_retry(
            factory.get(),
            "GET",
            url,
            retries=max(0, int(max_retries)),
            backoff=float(retry_backoff),
            timeout=REQUEST_TIMEOUT,
            cancel_event=cancel_event,
            allow_redirects=True,
        )
    except RequestCancelled as exc:
        raise FetchError("cancelled during request") from exc
    except requests.RequestException as exc:
        if _is_cancelled(cancel_event):
            raise FetchError("cancelled during request") from exc
        raise FetchError(f"request failed: {type(exc).__name__}: {exc}") from exc

    final_url = resp.url or ""
    final_host = (urlsplit(final_url).hostname or "").lower()
    if final_host == AUTH_HOST or "kc-form-login" in resp.text:
        raise FetchError("session expired (login redirect)")

    if resp.status_code != 200:
        raise FetchError(f"HTTP {resp.status_code}")

    if "/index/overview/" not in final_url:
        raise FetchError(
            f"unexpected response page (session expired?): {final_url.split('?')[0]}"
        )

    html = resp.text
    if not html.strip():
        raise FetchError("fetched HTML is empty")

    missing = [m for m in MARKERS if m not in html]
    if missing:
        hint = ""
        if "<app-root" in html or "Productsup Platform" in html:
            host = urlsplit(url).netloc
            hint = (
                f" (got the new Productsup app shell at {host}; check "
                "hosts.dataflow_base_url in config/settings.json)"
            )
        raise FetchError(
            f"marker(s) missing in fetched HTML: {', '.join(missing)}{hint}"
        )

    if _is_cancelled(cancel_event):
        raise FetchError("cancelled before write")

    try:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = out_file.with_name(f"{out_file.name}.tmp")
        tmp_file.write_text(html, encoding="utf-8")
        os.replace(tmp_file, out_file)
    except OSError as exc:
        try:
            out_file.with_name(f"{out_file.name}.tmp").unlink(missing_ok=True)
        except OSError:
            pass
        raise FetchError(f"cannot write {out_file}: {exc}") from exc

    return out_file


# ---------------------------------------------------------------------------
# Concurrency & batch fetch
# ---------------------------------------------------------------------------


def _thread_worker(
    factory: SessionFactory,
    task_queue: queue.Queue,
    total: int,
    opts: PipelineOptions,
    results: dict[str, Path | str],
    results_lock: threading.Lock,
    progress_state: dict[str, int],
    progress_lock: threading.Lock,
    worker_errors: list[str],
    worker_errors_lock: threading.Lock,
    on_progress: ProgressFn | None,
    cancel_event: threading.Event | None,
) -> None:
    """Worker thread that pulls channels from the shared queue."""
    try:
        while True:
            if _is_cancelled(cancel_event):
                break
            try:
                sel = task_queue.get_nowait()
            except queue.Empty:
                break

            status = "failed"
            try:
                status = _process_one(
                    factory,
                    sel,
                    opts,
                    results,
                    results_lock,
                    cancel_event,
                )
            except Exception as exc:  # noqa: BLE001
                with results_lock:
                    if sel.channel_id not in results:
                        results[sel.channel_id] = (
                            f"ERROR: {type(exc).__name__}: {exc}"
                        )
            finally:
                with progress_lock:
                    progress_state["completed"] += 1
                    done = progress_state["completed"]
                if on_progress:
                    try:
                        on_progress(done, total, sel, status)
                    except Exception:  # noqa: BLE001
                        pass
                task_queue.task_done()
    except Exception as exc:  # noqa: BLE001
        with worker_errors_lock:
            worker_errors.append(f"{type(exc).__name__}: {exc}")


def fetch_many(
    selections: list[Selection],
    opts: PipelineOptions,
    *,
    auth_file: Path | None = None,
    on_progress: ProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Path | str]:
    """
    Fetch all selections concurrently over HTTP requests.

    Returns {channel_id: html path} for successes and {channel_id: "ERROR: ..."}
    for failures. Raises FetchError only for setup problems.
    """
    if auth_file is None:
        auth_file = default_auth_file()
    if not isinstance(auth_file, Path):
        auth_file = Path(auth_file)
    if not auth_file.exists():
        raise FetchError(
            f"{auth_file} not found. Click Login in the GUI first."
        )

    seen: set[str] = set()
    for sel in selections:
        if not sel.channel_id:
            raise FetchError(
                "selection has empty channel_id: "
                f"site={sel.site_id} url={sel.dataflow_url}"
            )
        if sel.channel_id in seen:
            raise FetchError(f"duplicate channel_id in selections: {sel.channel_id}")
        seen.add(sel.channel_id)

    try:
        factory = SessionFactory(auth_file)
    except FocusError as exc:
        raise FetchError(str(exc)) from exc

    opts.html_dir.mkdir(parents=True, exist_ok=True)

    results: dict[str, Path | str] = {}
    todo: list[Selection] = []
    total = len(selections)

    progress_state = {"completed": 0}
    progress_lock = threading.Lock()
    worker_errors: list[str] = []
    worker_errors_lock = threading.Lock()

    for sel in selections:
        out_file = html_path_for(opts, sel.channel_id)
        if out_file.exists() and not opts.refresh and _is_non_empty_file(out_file):
            results[sel.channel_id] = out_file
            with progress_lock:
                progress_state["completed"] += 1
                done = progress_state["completed"]
            if on_progress:
                try:
                    on_progress(done, total, sel, "cached")
                except Exception:  # noqa: BLE001
                    pass
        else:
            todo.append(sel)

    if not todo:
        return results

    task_queue: queue.Queue[Selection] = queue.Queue()
    for sel in todo:
        task_queue.put(sel)

    results_lock = threading.Lock()
    worker_count = max(1, min(MAX_CONCURRENT_WORKERS, len(todo)))

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for _ in range(worker_count):
            executor.submit(
                _thread_worker,
                factory,
                task_queue,
                total,
                opts,
                results,
                results_lock,
                progress_state,
                progress_lock,
                worker_errors,
                worker_errors_lock,
                on_progress,
                cancel_event,
            )

    worker_error_msg = " | ".join(worker_errors) if worker_errors else ""

    # Drain remaining tasks if cancelled or if all workers exited early.
    while True:
        try:
            sel = task_queue.get_nowait()
        except queue.Empty:
            break

        err_text = CANCELLED_ERROR
        if worker_error_msg:
            err_text = f"ERROR: worker failed ({worker_error_msg})"

        with results_lock:
            if sel.channel_id not in results:
                results[sel.channel_id] = err_text

        with progress_lock:
            progress_state["completed"] += 1
            done = progress_state["completed"]

        if on_progress:
            try:
                status = "failed" if worker_error_msg else "cancelled"
                on_progress(done, total, sel, status)
            except Exception:  # noqa: BLE001
                pass

    return results


def _process_one(
    factory: SessionFactory,
    sel: Selection,
    opts: PipelineOptions,
    results: dict[str, Path | str],
    results_lock: threading.Lock,
    cancel_event: threading.Event | None,
) -> str:
    """Fetch one channel (retries handled by the shared HTTP helper). Thread-safe."""
    if _is_cancelled(cancel_event):
        with results_lock:
            results[sel.channel_id] = CANCELLED_ERROR
        return "cancelled"

    out_file = html_path_for(opts, sel.channel_id)

    try:
        _fetch_one(
            factory,
            sel,
            out_file,
            max_retries=opts.max_retries,
            retry_backoff=opts.retry_wait,
            cancel_event=cancel_event,
        )
    except FetchError as exc:
        if _is_cancelled(cancel_event):
            with results_lock:
                results[sel.channel_id] = CANCELLED_ERROR
            return "cancelled"
        with results_lock:
            results[sel.channel_id] = f"ERROR: {exc}"
        return "failed"
    except Exception as exc:  # noqa: BLE001
        with results_lock:
            results[sel.channel_id] = f"ERROR: {type(exc).__name__}: {exc}"
        return "failed"

    with results_lock:
        results[sel.channel_id] = out_file
    return "ok"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_non_empty_file(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _sleep_interruptibly(seconds: float, cancel_event: threading.Event | None) -> None:
    """Sleep in small slices so cancellation is noticed quickly."""
    if seconds <= 0:
        return
    slice_ = 0.2
    elapsed = 0.0
    while elapsed < seconds:
        if _is_cancelled(cancel_event):
            return
        time.sleep(min(slice_, seconds - elapsed))
        elapsed += slice_
