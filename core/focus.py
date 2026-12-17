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
      within ``focus_min_interval``..``focus_max_interval`` and inserts a
      random cooldown after every batch of requests, avoiding a fixed
      cadence or burst even with several workers.
    * 429 / 503 responses honour Retry-After and block every worker for the
      cooldown, so the server's rate limiter is respected.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import requests

from .http_retry import jitter_seconds
from .settings import section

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
REQUEST_TIMEOUT = float(_http["request_timeout"])
MAX_RETRIES = int(_http["focus_max_retries"])
RETRY_BACKOFF = float(_retry["backoff"])
MAX_RETRY_DELAY = float(_retry["max_retry_delay"])
RETRY_STATUSES = frozenset(int(code) for code in _retry["statuses"])

DEFAULT_USER_AGENT = str(_http["user_agent"])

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


@dataclass
class FocusPage:
    """Outcome of fetching one focus page."""

    target: FocusTarget
    html: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.html is not None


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
    ``batch_pause_min``..``batch_pause_max`` cooldown. ``block`` pauses all
    workers until a retry/Retry-After cooldown passes.
    """

    def __init__(
        self,
        min_interval: float,
        max_interval: float | None = None,
        *,
        batch_every: int = 0,
        batch_pause_min: float = 0.0,
        batch_pause_max: float = 0.0,
        rng: object | None = None,
    ) -> None:
        self._min_interval = max(0.0, float(min_interval))
        upper = self._min_interval if max_interval is None else float(max_interval)
        self._max_interval = max(self._min_interval, upper)
        self._batch_every = max(0, int(batch_every))
        self._batch_pause_min = max(0.0, float(batch_pause_min))
        self._batch_pause_max = max(self._batch_pause_min, float(batch_pause_max))
        self._rng = rng or random
        self._acquired = 0
        self._next_start = 0.0
        self._blocked_until = 0.0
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

    def acquire(self, cancel_event: threading.Event | None = None) -> bool:
        """Wait for a request slot; returns False when cancelled."""
        while True:
            if _is_cancelled(cancel_event):
                return False
            with self._cond:
                now = time.monotonic()
                ready_at = max(self._next_start, self._blocked_until)
                if now >= ready_at:
                    self._next_start = now + self._sample_interval()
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


GATE = RequestGate(
    MIN_REQUEST_INTERVAL,
    MAX_REQUEST_INTERVAL,
    batch_every=BATCH_PAUSE_EVERY,
    batch_pause_min=BATCH_PAUSE_MIN,
    batch_pause_max=BATCH_PAUSE_MAX,
)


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
    timeout: float = REQUEST_TIMEOUT,
    retries: int = MAX_RETRIES,
    cancel_event: threading.Event | None = None,
) -> FocusPage:
    """Fetch one focus page with pacing and retries. Never raises for HTTP errors."""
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
            return FocusPage(target, html=resp.text)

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


def fetch_pages(
    targets: list[FocusTarget],
    site_id: str,
    channel_id: str,
    auth_file: Path,
    *,
    workers: int = WORKERS,
    timeout: float = REQUEST_TIMEOUT,
    retries: int = MAX_RETRIES,
    gate: RequestGate | None = None,
    cancel_event: threading.Event | None = None,
) -> list[FocusPage]:
    """
    Fetch focus pages for `targets` with a bounded thread pool.

    Returns one FocusPage per target, in the same order. Setup problems
    (missing / unreadable auth file) raise FocusError; per-page failures are
    reported in FocusPage.error.

    Concurrency is bounded globally by the persistent session pool (sized to
    the largest `workers` requested) and by the shared RequestGate, so
    multiple channels / callers cannot exceed the configured politeness.
    """
    if not targets:
        return []

    factory = SessionFactory(auth_file)
    gate = gate or GATE
    worker_count = max(1, min(int(workers), len(targets)))
    session_pool = _get_session_pool(auth_file, factory, worker_count)
    results: list[FocusPage | None] = [None] * len(targets)

    def run(index: int) -> None:
        session = session_pool.borrow(cancel_event)
        if session is None:
            results[index] = FocusPage(targets[index], error="cancelled")
            return
        try:
            results[index] = _fetch_one(
                session,
                targets[index],
                site_id,
                channel_id,
                gate=gate,
                timeout=timeout,
                retries=retries,
                cancel_event=cancel_event,
            )
        finally:
            session_pool.release(session)

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(run, i) for i in range(len(targets))]
        for idx, future in enumerate(futures):
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001
                results[idx] = FocusPage(
                    targets[idx],
                    error=f"fetch crashed: {type(exc).__name__}: {exc}",
                )

    return [
        page
        if page is not None
        else FocusPage(targets[i], error="internal: no fetch outcome")
        for i, page in enumerate(results)
    ]
