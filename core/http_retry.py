"""Shared HTTP retry helper for every requests call in the project.

Retries transient transport errors and retryable HTTP statuses (429/5xx)
with exponential backoff. Cancellation is checked between attempts.
"""

from __future__ import annotations

import random
import threading
import time

import requests

from .settings import on_reload, section

_retry = section("http")["retry"]

DEFAULT_RETRIES = int(_retry["retries"])          # retries after the first attempt
DEFAULT_BACKOFF = float(_retry["backoff"])        # seconds; doubles per retry
RETRY_JITTER = float(_retry.get("jitter", 0.2))   # +/- fraction on waits
MAX_RETRY_DELAY = float(_retry["max_retry_delay"])

RETRY_STATUSES = frozenset(int(code) for code in _retry["statuses"])


def _refresh_from_settings() -> None:
    """Re-derive retry defaults after ``settings.reload_settings``."""
    global _retry, DEFAULT_RETRIES, DEFAULT_BACKOFF
    global RETRY_JITTER, MAX_RETRY_DELAY, RETRY_STATUSES
    _retry = section("http").get("retry", {})
    DEFAULT_RETRIES = int(_retry.get("retries", DEFAULT_RETRIES))
    DEFAULT_BACKOFF = float(_retry.get("backoff", DEFAULT_BACKOFF))
    RETRY_JITTER = float(_retry.get("jitter", RETRY_JITTER))
    MAX_RETRY_DELAY = float(_retry.get("max_retry_delay", MAX_RETRY_DELAY))
    statuses = _retry.get("statuses")
    if statuses is not None:
        RETRY_STATUSES = frozenset(int(code) for code in statuses)


on_reload(_refresh_from_settings)


class RequestCancelled(requests.RequestException):
    """Raised when a retry wait is interrupted by cancellation."""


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


def jitter_seconds(seconds: float, jitter: float | None = None) -> float:
    """Scale a wait by a random factor in [1-jitter, 1+jitter]."""
    if seconds <= 0:
        return 0.0
    frac = RETRY_JITTER if jitter is None else max(0.0, float(jitter))
    if frac <= 0:
        return seconds
    return seconds * random.uniform(1.0 - frac, 1.0 + frac)


def _retry_after_seconds(resp: requests.Response) -> float:
    value = (resp.headers.get("Retry-After") or "").strip()
    if not value:
        return 0.0
    try:
        return max(0.0, min(float(value), MAX_RETRY_DELAY))
    except ValueError:
        return 0.0


def request_with_retry(
    session,
    method: str,
    url: str,
    *,
    retries: int | None = None,
    backoff: float | None = None,
    timeout: float | tuple[float, float] = 90,
    cancel_event: threading.Event | None = None,
    retry_statuses: frozenset[int] | None = None,
    **kwargs,
) -> requests.Response:
    """
    Send one HTTP request, retrying transient failures.

    `session` can be a requests.Session or the requests module itself
    (anything exposing `.request(method, url, ...)`).
    Raises the last requests.RequestException if all attempts fail;
    returns the last response even if it is still a retryable status
    after retries are exhausted (callers handle HTTP status errors).

    ``retries``, ``backoff`` and ``retry_statuses`` default to the current
    ``http.retry`` settings (re-read after a config reload).
    """
    if retries is None:
        retries = DEFAULT_RETRIES
    if backoff is None:
        backoff = DEFAULT_BACKOFF
    if retry_statuses is None:
        retry_statuses = RETRY_STATUSES
    retries = max(0, int(retries))
    method = method.upper()
    last_error: requests.RequestException | None = None

    for attempt in range(retries + 1):
        if _is_cancelled(cancel_event):
            raise RequestCancelled("request cancelled")
        try:
            resp = session.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= retries:
                raise
            _sleep_interruptibly(
                jitter_seconds(backoff * (2 ** attempt)), cancel_event
            )
            continue

        if resp.status_code not in retry_statuses or attempt >= retries:
            return resp

        delay = max(
            jitter_seconds(backoff * (2 ** attempt)),
            _retry_after_seconds(resp),
        )
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
        _sleep_interruptibly(min(delay, MAX_RETRY_DELAY), cancel_event)

    if last_error is not None:
        raise last_error
    raise requests.RequestException("request failed after retries")
