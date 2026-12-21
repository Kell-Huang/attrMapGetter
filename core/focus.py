"""
Shared focus-page fetching layer.

Both Twig resolution (core.twig) and rulebox detail retrieval (core.rulebox)
read per-attribute focus pages from dataflow.productsup.com. This module owns
the requests.Session setup, focus URL routing, polite pacing/retry behaviour
and the reusable connection pool so the two features share one implementation.

No browser is launched; cookies come from pu_auth.json written by the
browserless login flow (`core.login`, triggered from the GUI Login button).

Speed without bursting:
    * A persistent per-thread-safe Session pool keeps HTTP keep-alive
      connections warm across channels (a fresh TLS connection to Productsup
      costs several seconds, while reusing one is ~2s per page).
    * A process-wide RequestGate randomizes spacing between request starts
      within ``focus_min_interval``..``focus_max_interval``, inserts a
      random cooldown after every batch of requests and optionally caps
      starts over a rolling minute (``focus_max_requests_per_minute``),
      avoiding a fixed cadence or burst even with several workers.
    * Requests stream back as they complete (:func:`iter_requests`) so
      callers can parse and drop large pages immediately.
    * 429 / 503 responses honour Retry-After and block every worker for the
      cooldown, so the server's rate limiter is respected.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from collections import deque
from concurrent.futures import (
    FIRST_COMPLETED,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

import requests

from .http_retry import jitter_seconds
from .settings import on_reload, section

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_hosts = section("hosts")
_endpoints = section("endpoints")
_http = section("http")
_retry = _http["retry"]

FOCUS_HOST = str(_hosts["dataflow_base_url"]).rstrip("/")
AUTH_HOST = str(_hosts["auth_host"])
REFERER = str(_hosts["referer"])

STAGE_INTERMEDIATE = "intermediate"
STAGE_EXPORT = "export"
STAGES = (STAGE_EXPORT, STAGE_INTERMEDIATE)

# intermediate focus pages address the attribute by name; export focus pages
# address it by field id (e.g. "c:149650944").
FOCUS_INTERMEDIATE = FOCUS_HOST + str(_endpoints["focus_intermediate"])
FOCUS_EXPORT = FOCUS_HOST + str(_endpoints["focus_export"])

WORKERS = int(_http["focus_workers"])
MIN_REQUEST_INTERVAL = float(_http.get("focus_min_interval", 0.25))
MAX_REQUEST_INTERVAL = max(
    MIN_REQUEST_INTERVAL, float(_http.get("focus_max_interval", MIN_REQUEST_INTERVAL))
)
BATCH_PAUSE_EVERY = int(_http.get("focus_batch_pause_every", 30))
BATCH_PAUSE_MIN = float(_http.get("focus_batch_pause_min", 5.0))
BATCH_PAUSE_MAX = max(
    BATCH_PAUSE_MIN, float(_http.get("focus_batch_pause_max", 15.0))
)
MAX_REQUESTS_PER_MINUTE = max(
    0.0, float(_http.get("focus_max_requests_per_minute", 0) or 0)
)
REQUEST_TIMEOUT = float(_http["request_timeout"])
MAX_RETRIES = int(_http["focus_max_retries"])
RETRY_BACKOFF = float(_retry["backoff"])
MAX_RETRY_DELAY = float(_retry["max_retry_delay"])
RETRY_STATUSES = frozenset(int(code) for code in _retry["statuses"])

DEFAULT_USER_AGENT = str(_http["user_agent"])


def _refresh_from_settings() -> None:
    """Re-derive focus tunables (and the request gate) after a reload."""
    global _hosts, _endpoints, _http, _retry
    global FOCUS_HOST, AUTH_HOST, REFERER, FOCUS_INTERMEDIATE, FOCUS_EXPORT
    global WORKERS, MIN_REQUEST_INTERVAL, MAX_REQUEST_INTERVAL
    global BATCH_PAUSE_EVERY, BATCH_PAUSE_MIN, BATCH_PAUSE_MAX
    global MAX_REQUESTS_PER_MINUTE, REQUEST_TIMEOUT, MAX_RETRIES
    global RETRY_BACKOFF, MAX_RETRY_DELAY, RETRY_STATUSES, DEFAULT_USER_AGENT
    global GATE
    _hosts = section("hosts")
    _endpoints = section("endpoints")
    _http = section("http")
    _retry = _http.get("retry", {})
    old_host = FOCUS_HOST
    FOCUS_HOST = str(_hosts.get("dataflow_base_url", FOCUS_HOST)).rstrip("/")
    AUTH_HOST = str(_hosts.get("auth_host", AUTH_HOST))
    REFERER = str(_hosts.get("referer", REFERER))
    inter_template = _endpoints.get("focus_intermediate")
    if inter_template is None:
        inter_template = (
            FOCUS_INTERMEDIATE[len(old_host):]
            if FOCUS_INTERMEDIATE.startswith(old_host)
            else ""
        )
    export_template = _endpoints.get("focus_export")
    if export_template is None:
        export_template = (
            FOCUS_EXPORT[len(old_host):]
            if FOCUS_EXPORT.startswith(old_host)
            else ""
        )
    FOCUS_INTERMEDIATE = FOCUS_HOST + str(inter_template)
    FOCUS_EXPORT = FOCUS_HOST + str(export_template)
    WORKERS = int(_http.get("focus_workers", WORKERS))
    MIN_REQUEST_INTERVAL = float(
        _http.get("focus_min_interval", MIN_REQUEST_INTERVAL)
    )
    MAX_REQUEST_INTERVAL = max(
        MIN_REQUEST_INTERVAL,
        float(_http.get("focus_max_interval", MAX_REQUEST_INTERVAL)),
    )
    BATCH_PAUSE_EVERY = int(
        _http.get("focus_batch_pause_every", BATCH_PAUSE_EVERY)
    )
    BATCH_PAUSE_MIN = float(
        _http.get("focus_batch_pause_min", BATCH_PAUSE_MIN)
    )
    BATCH_PAUSE_MAX = max(
        BATCH_PAUSE_MIN,
        float(_http.get("focus_batch_pause_max", BATCH_PAUSE_MAX)),
    )
    MAX_REQUESTS_PER_MINUTE = max(
        0.0,
        float(
            _http.get(
                "focus_max_requests_per_minute", MAX_REQUESTS_PER_MINUTE
            )
            or 0
        ),
    )
    REQUEST_TIMEOUT = float(_http.get("request_timeout", REQUEST_TIMEOUT))
    MAX_RETRIES = int(_http.get("focus_max_retries", MAX_RETRIES))
    RETRY_BACKOFF = float(_retry.get("backoff", RETRY_BACKOFF))
    MAX_RETRY_DELAY = float(_retry.get("max_retry_delay", MAX_RETRY_DELAY))
    if "statuses" in _retry:
        RETRY_STATUSES = frozenset(int(code) for code in _retry["statuses"])
    DEFAULT_USER_AGENT = str(_http.get("user_agent", DEFAULT_USER_AGENT))
    GATE = _build_gate()


_EXPORT_HREF_RE = re.compile(
    r'href="/index/slimedit/site/(?P<site>\d+)/channel/(?P<chan>\d+)'
    r'/ef/(?P<field>[^/"]+)/focus/export"[^>]*title="(?P<title>[^"]*)"'
)


class FocusError(Exception):
    """Raised only for setup problems (missing / unreadable auth file)."""


@dataclass(frozen=True)
class FocusTarget:
    """One focus page to fetch."""

    stage: str          # STAGE_INTERMEDIATE | STAGE_EXPORT
    attr: str           # attribute name as it appears in the report
    url_id: str         # attribute name (intermediate) or field id (export)

    @property
    def key(self) -> tuple[str, str]:
        return (self.stage, self.attr)


@dataclass(frozen=True)
class FocusRequest:
    """One focus page fetch bound to a concrete (site, channel) context."""

    target: FocusTarget
    site_id: str
    channel_id: str


@dataclass
class FocusPage:
    """Outcome of fetching one focus page."""

    target: FocusTarget
    html: str | None = None
    error: str | None = None
    # Cookies of the session that fetched this page (name, value, domain,
    # path), e.g. a PHPSESSID rotated by the focus response so follow-up
    # POSTs can reuse the same server-side session. Not logged/compared.
    cookies: tuple[tuple[str, str, str, str], ...] = field(
        default=(), repr=False, compare=False
    )

    @property
    def ok(self) -> bool:
        return self.error is None and self.html is not None


def _cookie_snapshot(
    session: requests.Session,
) -> tuple[tuple[str, str, str, str], ...]:
    """Snapshot a session's cookie jar as plain tuples."""
    try:
        return tuple(
            (
                str(cookie.name),
                str(cookie.value),
                str(cookie.domain or ""),
                str(cookie.path or "/"),
            )
            for cookie in session.cookies
        )
    except Exception:  # noqa: BLE001 - cookie snapshot is best-effort
        return ()


# ---------------------------------------------------------------------------
# Export field-id map
# ---------------------------------------------------------------------------


def export_field_ids(html_text: str) -> dict[str, str]:
    """Map export attribute name -> field id, from the overview HTML."""
    import html as htmllib

    mapping: dict[str, str] = {}
    for m in _EXPORT_HREF_RE.finditer(html_text):
        name = htmllib.unescape(m.group("title")).strip()
        if name and name not in mapping:
            mapping[name] = m.group("field")
    return mapping


# ---------------------------------------------------------------------------
# URL + session
# ---------------------------------------------------------------------------


def focus_url(
    site_id: str,
    channel_id: str,
    stage: str,
    url_id: str,
) -> str:
    """Build the focus page URL for one stage / attribute identifier."""
    if stage == STAGE_INTERMEDIATE:
        return FOCUS_INTERMEDIATE.format(
            site=site_id,
            chan=channel_id,
            attr=quote(str(url_id), safe=""),
        )
    if stage == STAGE_EXPORT:
        return FOCUS_EXPORT.format(
            site=site_id,
            chan=channel_id,
            field=quote(str(url_id), safe=""),
        )
    raise ValueError(f"unknown focus stage: {stage!r}")


class SessionFactory:
    """Creates requests.Sessions preloaded with the saved login cookies."""

    def __init__(self, auth_file: Path) -> None:
        if not isinstance(auth_file, Path):
            auth_file = Path(auth_file)
        if not auth_file.exists():
            raise FocusError(f"{auth_file} not found. Log in first.")
        try:
            state = json.loads(auth_file.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise FocusError(f"cannot read {auth_file}: {exc}") from exc

        self._cookies = [
            (c["name"], c["value"], c.get("domain", ""), c.get("path", "/"))
            for c in state.get("cookies", [])
        ]
        self._headers = {
            "User-Agent": state.get("user_agent") or DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": REFERER,
        }
        self._local = threading.local()

    def new_session(self) -> requests.Session:
        session = requests.Session()
        for name, value, domain, path in self._cookies:
            session.cookies.set(name, value, domain=domain, path=path)
        session.headers.update(self._headers)
        return session

    def get(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self.new_session()
            self._local.session = session
        return session


# ---------------------------------------------------------------------------
# Process-wide pacing gate + persistent session pool
# ---------------------------------------------------------------------------


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _sleep_interruptibly(seconds: float, cancel_event: threading.Event | None) -> None:
    if seconds <= 0:
        return
    slice_ = 0.2
    elapsed = 0.0
    while elapsed < seconds:
        if _is_cancelled(cancel_event):
            return
        time.sleep(min(slice_, seconds - elapsed))
        elapsed += slice_


class RequestGate:
    """
    Process-wide pacing gate shared by all focus-page requests.

    ``acquire`` spaces request starts across every worker by a random
    interval in [``min_interval``, ``max_interval``]. After every
    ``batch_every`` acquisitions it pauses all workers for a random
    ``batch_pause_min``..``batch_pause_max`` cooldown. When
    ``max_per_minute`` is positive, at most that many starts are allowed
    within any rolling 60 seconds. ``block`` pauses all workers until a
    retry/Retry-After cooldown passes.
    """

    def __init__(
        self,
        min_interval: float,
        max_interval: float | None = None,
        *,
        batch_every: int = 0,
        batch_pause_min: float = 0.0,
        batch_pause_max: float = 0.0,
        max_per_minute: float = 0.0,
        rng: object | None = None,
    ) -> None:
        self._min_interval = max(0.0, float(min_interval))
        upper = self._min_interval if max_interval is None else float(max_interval)
        self._max_interval = max(self._min_interval, upper)
        self._batch_every = max(0, int(batch_every))
        self._batch_pause_min = max(0.0, float(batch_pause_min))
        self._batch_pause_max = max(self._batch_pause_min, float(batch_pause_max))
        self._max_per_minute = max(0.0, float(max_per_minute))
        self._rng = rng or random
        self._acquired = 0
        self._next_start = 0.0
        self._blocked_until = 0.0
        self._recent: deque[float] = deque()
        self._cond = threading.Condition()

    @property
    def min_interval(self) -> float:
        return self._min_interval

    def _sample_interval(self) -> float:
        if self._max_interval > self._min_interval:
            return self._rng.uniform(self._min_interval, self._max_interval)
        return self._min_interval

    def _sample_batch_pause(self) -> float:
        if self._batch_pause_max > self._batch_pause_min:
            return self._rng.uniform(
                self._batch_pause_min, self._batch_pause_max
            )
        return self._batch_pause_min

    def _rpm_ready_at(self, now: float) -> float:
        """Earliest start time allowed by the rolling one-minute window."""
        if self._max_per_minute <= 0:
            return 0.0
        cutoff = now - 60.0
        recent = self._recent
        while recent and recent[0] <= cutoff:
            recent.popleft()
        if len(recent) < self._max_per_minute:
            return 0.0
        return recent[0] + 60.0

    def acquire(self, cancel_event: threading.Event | None = None) -> bool:
        """Wait for a request slot; returns False when cancelled."""
        while True:
            if _is_cancelled(cancel_event):
                return False
            with self._cond:
                now = time.monotonic()
                ready_at = max(
                    self._next_start,
                    self._blocked_until,
                    self._rpm_ready_at(now),
                )
                if now >= ready_at:
                    self._next_start = now + self._sample_interval()
                    if self._max_per_minute > 0:
                        self._recent.append(now)
                    if self._batch_every:
                        self._acquired += 1
                        if self._acquired >= self._batch_every:
                            self._acquired = 0
                            pause = self._sample_batch_pause()
                            if pause > 0:
                                self._blocked_until = max(
                                    self._blocked_until, now + pause
                                )
                    return True
                wait_for = ready_at - now
            _sleep_interruptibly(wait_for, cancel_event)

    def block(self, seconds: float) -> None:
        """Pause every worker for at least ``seconds`` from now."""
        if seconds <= 0:
            return
        until = time.monotonic() + seconds
        with self._cond:
            if until > self._blocked_until:
                self._blocked_until = until
            self._cond.notify_all()


def _build_gate() -> RequestGate:
    return RequestGate(
        MIN_REQUEST_INTERVAL,
        MAX_REQUEST_INTERVAL,
        batch_every=BATCH_PAUSE_EVERY,
        batch_pause_min=BATCH_PAUSE_MIN,
        batch_pause_max=BATCH_PAUSE_MAX,
        max_per_minute=MAX_REQUESTS_PER_MINUTE,
    )


GATE = _build_gate()
on_reload(_refresh_from_settings)


class SessionPool:
    """
    Small bounded pool of reusable requests.Sessions.

    Keeping sessions alive avoids paying TCP/TLS setup on every new worker
    thread (and every channel). The pool size is the global cap on concurrent
    focus requests in this process.
    """

    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory
        self._cond = threading.Condition()
        self._idle: list[requests.Session] = []
        self._total = 0
        self._max = 1

    def configure(self, max_sessions: int) -> None:
        with self._cond:
            self._max = max(self._max, max(1, int(max_sessions)))
            self._cond.notify_all()

    def borrow(
        self, cancel_event: threading.Event | None = None
    ) -> requests.Session | None:
        with self._cond:
            while True:
                if _is_cancelled(cancel_event):
                    return None
                if self._idle:
                    return self._idle.pop()
                if self._total < self._max:
                    self._total += 1
                    break
                self._cond.wait(timeout=0.2)
        try:
            return self._factory.new_session()
        except BaseException:
            with self._cond:
                self._total -= 1
                self._cond.notify()
            raise

    def release(self, session: requests.Session) -> None:
        with self._cond:
            self._idle.append(session)
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            idle, self._idle = self._idle, []
        for session in idle:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


_pools_lock = threading.Lock()
# key -> (auth signature, session pool)
_pools: dict[str, tuple[tuple[str, int, int], SessionPool]] = {}


def _auth_signature(auth_file: Path) -> tuple[str, int, int]:
    stat = auth_file.stat()
    return (str(auth_file.resolve()), stat.st_mtime_ns, stat.st_size)


def _get_session_pool(
    auth_file: Path,
    factory: SessionFactory,
    max_sessions: int,
) -> SessionPool:
    signature = _auth_signature(auth_file)
    key = signature[0]
    with _pools_lock:
        entry = _pools.get(key)
        if entry is None or entry[0] != signature:
            if entry is not None:
                entry[1].close()
            pool = SessionPool(factory)
            _pools[key] = (signature, pool)
        else:
            pool = entry[1]
    pool.configure(max_sessions)
    return pool


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _retry_delay(attempt: int) -> float:
    base = min(RETRY_BACKOFF * (2 ** attempt), MAX_RETRY_DELAY)
    return min(jitter_seconds(base), MAX_RETRY_DELAY)


def _retry_after_seconds(resp: requests.Response) -> float:
    value = (resp.headers.get("Retry-After") or "").strip()
    if not value:
        return 0.0
    try:
        return max(0.0, min(float(value), MAX_RETRY_DELAY))
    except ValueError:
        return 0.0


def _fetch_one(
    session: requests.Session,
    target: FocusTarget,
    site_id: str,
    channel_id: str,
    *,
    gate: RequestGate | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    cancel_event: threading.Event | None = None,
) -> FocusPage:
    """Fetch one focus page with pacing and retries. Never raises for HTTP errors."""
    if timeout is None:
        timeout = REQUEST_TIMEOUT
    if retries is None:
        retries = MAX_RETRIES
    url = focus_url(site_id, channel_id, target.stage, target.url_id)
    gate = gate or GATE
    retries = max(0, int(retries))
    last_error: str | None = None

    for attempt in range(retries + 1):
        if not gate.acquire(cancel_event):
            return FocusPage(target, error="cancelled")
        if _is_cancelled(cancel_event):
            return FocusPage(target, error="cancelled")

        try:
            resp = session.get(url, timeout=timeout, allow_redirects=True)
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                _sleep_interruptibly(_retry_delay(attempt), cancel_event)
            continue

        if AUTH_HOST in (resp.url or ""):
            return FocusPage(target, error="session expired (login redirect)")

        if resp.status_code == 200:
            # A focus URL that the app does not recognise redirects to the
            # overview page.
            if "/focus/" not in (resp.url or ""):
                last_error = "focus route not resolved (redirected to overview)"
                if attempt < retries:
                    _sleep_interruptibly(_retry_delay(attempt), cancel_event)
                continue
            return FocusPage(
                target,
                html=resp.text,
                cookies=_cookie_snapshot(session),
            )

        last_error = f"HTTP {resp.status_code}"
        if resp.status_code not in RETRY_STATUSES:
            return FocusPage(target, error=last_error)
        if attempt >= retries:
            continue

        backoff = _retry_delay(attempt)
        retry_after = _retry_after_seconds(resp)
        if resp.status_code in (429, 503):
            # Back off globally so the other workers do not immediately
            # trigger the limiter again while we wait.
            gate.block(min(max(backoff, retry_after), MAX_RETRY_DELAY))
        else:
            _sleep_interruptibly(
                min(max(backoff, retry_after), MAX_RETRY_DELAY),
                cancel_event,
            )

    return FocusPage(target, error=last_error or "unknown error")


def iter_requests(
    requests: list[FocusRequest],
    auth_file: Path,
    *,
    workers: int | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    gate: RequestGate | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Iterator[tuple[int, FocusRequest, FocusPage]]:
    """
    Fetch focus pages for heterogeneous (site, channel, target) requests and
    yield ``(index, request, page)`` in completion order.

    Setup problems (missing / unreadable auth file) raise FocusError; per-page
    failures are reported in FocusPage.error. ``on_progress(done, total)`` is
    called before each yielded page. Concurrency is bounded globally by the
    persistent session pool and the shared RequestGate. Consumers must close
    the generator (or break out of the loop) to cancel requests that have not
    started yet.
    """
    if not requests:
        return

    if workers is None:
        workers = WORKERS
    if timeout is None:
        timeout = REQUEST_TIMEOUT
    if retries is None:
        retries = MAX_RETRIES
    factory = SessionFactory(auth_file)
    gate = gate or GATE
    total = len(requests)
    worker_count = max(1, min(int(workers), total))
    session_pool = _get_session_pool(auth_file, factory, worker_count)

    def run(index: int) -> FocusPage:
        request = requests[index]
        session = session_pool.borrow(cancel_event)
        if session is None:
            return FocusPage(request.target, error="cancelled")
        try:
            return _fetch_one(
                session,
                request.target,
                request.site_id,
                request.channel_id,
                gate=gate,
                timeout=timeout,
                retries=retries,
                cancel_event=cancel_event,
            )
        except Exception as exc:  # noqa: BLE001
            return FocusPage(
                request.target,
                error=f"fetch crashed: {type(exc).__name__}: {exc}",
            )
        finally:
            session_pool.release(session)

    pool = ThreadPoolExecutor(max_workers=worker_count)
    # Only a small window of futures is kept in flight: a finished FocusPage
    # (and its multi-megabyte HTML string) is dropped as soon as it is
    # yielded, and a slow consumer cannot let the whole batch pile up in
    # memory. The window has enough spare slots for workers to stay busy.
    max_in_flight = max(2, worker_count * 2)
    next_index = 0
    index_by_future: dict[object, int] = {}
    pending: set[object] = set()

    def submit_next() -> None:
        nonlocal next_index
        if next_index >= total:
            return
        future = pool.submit(run, next_index)
        index_by_future[future] = next_index
        pending.add(future)
        next_index += 1

    try:
        while next_index < total and len(index_by_future) < max_in_flight:
            submit_next()
        done = 0
        while pending:
            completed, pending = wait(
                pending, return_when=FIRST_COMPLETED
            )
            while completed:
                future = completed.pop()
                index = index_by_future.pop(future)
                request = requests[index]
                try:
                    page = future.result()
                except Exception as exc:  # noqa: BLE001
                    page = FocusPage(
                        request.target,
                        error=f"fetch crashed: {type(exc).__name__}: {exc}",
                    )
                # Refill the window before yielding so workers keep fetching
                # while the caller parses the page just handed to it.
                submit_next()
                done += 1
                if on_progress is not None:
                    try:
                        on_progress(done, total)
                    except Exception:  # noqa: BLE001
                        pass
                yield index, request, page
                # Drop the consumed page before waiting on the next one so
                # only the page currently in the caller's hands is retained.
                page = None  # type: ignore[assignment]
                future = None  # type: ignore[assignment]
    finally:
        for future in list(index_by_future):
            future.cancel()
        index_by_future.clear()
        pending.clear()
        pool.shutdown(wait=False, cancel_futures=True)


def fetch_requests(
    requests: list[FocusRequest],
    auth_file: Path,
    *,
    workers: int | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    gate: RequestGate | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[FocusPage]:
    """
    Fetch focus pages for heterogeneous (site, channel, target) requests.

    Returns one FocusPage per request, in the same order. Thin collector over
    :func:`iter_requests` kept for callers that want the whole list (Twig).
    """
    if not requests:
        return []
    results: list[FocusPage | None] = [None] * len(requests)
    for index, _request, page in iter_requests(
        requests,
        auth_file,
        workers=workers,
        timeout=timeout,
        retries=retries,
        gate=gate,
        cancel_event=cancel_event,
        on_progress=on_progress,
    ):
        results[index] = page
    return [
        page
        if page is not None
        else FocusPage(requests[i].target, error="internal: no fetch outcome")
        for i, page in enumerate(results)
    ]


def fetch_pages(
    targets: list[FocusTarget],
    site_id: str,
    channel_id: str,
    auth_file: Path,
    *,
    workers: int | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    gate: RequestGate | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[FocusPage]:
    """
    Fetch focus pages for ``targets`` under one (site, channel) context.

    Returns one FocusPage per target, in the same order. See
    :func:`fetch_requests` for pacing/progress details.
    """
    if not targets:
        return []
    requests = [
        FocusRequest(target, site_id, channel_id) for target in targets
    ]
    return fetch_requests(
        requests,
        auth_file,
        workers=workers,
        timeout=timeout,
        retries=retries,
        gate=gate,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )
