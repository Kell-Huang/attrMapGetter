"""Session file helpers (auth cookies saved as pu_auth.json).

Cookie ``expires`` values are client-side metadata only (the browser may
drop a cookie earlier than the server-side session actually expires, and
requests keeps sending saved cookies regardless).  The expiry helpers
here are diagnostic only; run gating and user prompts rely on actual
server responses instead (see :func:`is_auth_failure_message`).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from . import models
from .settings import section

_AUTH_FAILURE_RE = re.compile(
    r"unauthor|session expired|login redirect"
    r"|\b(?:http|status|error|code)\b\s*[:=]?\s*(?:401|403)\b"
    r"|\b(?:401|403)\s+(?:unauthori[sz]ed|forbidden)\b",
    re.IGNORECASE,
)


def _resolve_auth_file(auth_file: Path | None) -> Path:
    if auth_file is None:
        return models.default_auth_file()
    return auth_file if isinstance(auth_file, Path) else Path(auth_file)


def session_exists(auth_file: Path | None = None) -> bool:
    """True when the auth file exists and is non-empty."""
    target = _resolve_auth_file(auth_file)
    try:
        return target.exists() and target.stat().st_size > 0
    except OSError:
        return False


def remove_session(auth_file: Path | None = None) -> None:
    """Delete the auth file if present. Best-effort."""
    target = _resolve_auth_file(auth_file)
    try:
        if target.exists():
            target.unlink()
    except OSError:
        pass


def _dataflow_host() -> str:
    base = str(section("hosts").get("dataflow_base_url", "") or "")
    return (urlparse(base).hostname or "").lower()


def _cookie_applies(cookie: dict, host: str) -> bool:
    """Whether a saved cookie would be sent to ``host``.

    Mirrors the request-domain matching used for session cookies: a
    leading dot matches the domain and its subdomains, otherwise only the
    exact host matches. Cookies without domain information are treated as
    applicable (requests would send them everywhere).
    """
    domain = str(cookie.get("domain") or "").strip().lower()
    if not host or not domain:
        return True
    bare = domain.lstrip(".")
    if domain.startswith("."):
        return host == bare or host.endswith("." + bare)
    return host == bare


def is_auth_failure_message(message: object) -> bool:
    """True when text indicates a real server-side auth/session failure.

    Covers API 401/403 errors, unauthorized wording and dataflow focus or
    overview redirects to the login page ("session expired (login
    redirect)"). Used to decide when to ask the user to log in again.
    """
    return bool(_AUTH_FAILURE_RE.search(str(message or "")))


def session_expiry(auth_file: Path | None = None) -> float | None:
    """Earliest expiry epoch among cookies sent to the dataflow host.

    Diagnostic metadata only: the saved cookie ``expires`` value does not
    reliably predict when the server-side dataflow session stops working.
    Reads the Playwright-compatible ``storage_state`` file written by the
    login flow and returns the smallest ``expires`` value of cookies that
    apply to the host in ``hosts.dataflow_base_url``. Returns ``None`` when
    the file is missing/unreadable or none of the applicable cookies has
    an expiry (session-only cookies).
    """
    target = _resolve_auth_file(auth_file)
    try:
        if not target.exists():
            return None
        state = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cookies = state.get("cookies") if isinstance(state, dict) else None
    if not isinstance(cookies, list):
        return None
    host = _dataflow_host()
    expiries: list[float] = []
    for cookie in cookies:
        if not isinstance(cookie, dict) or not _cookie_applies(cookie, host):
            continue
        exp = cookie.get("expires", -1)
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            continue
        if exp > 0:
            expiries.append(float(exp))
    return min(expiries) if expiries else None


def session_remaining_minutes(
    auth_file: Path | None = None,
    *,
    now: float | None = None,
) -> int | None:
    """Minutes until the dataflow session cookie expires (negative = ago).

    Returns ``None`` when there is no expiry information.
    """
    expiry = session_expiry(auth_file)
    if expiry is None:
        return None
    current = time.time() if now is None else now
    return int((expiry - current) // 60)


def format_remaining(minutes: int) -> str:
    """Render a remaining-minutes value like ``expires in 2h 41m``."""
    if minutes >= 0:
        if minutes >= 60:
            hours, mins = divmod(minutes, 60)
            return f"expires in {hours}h {mins}m"
        return f"expires in {minutes} min"
    elapsed = -minutes
    if elapsed >= 60:
        hours, mins = divmod(elapsed, 60)
        return f"expired {hours}h {mins}m ago"
    return f"expired {elapsed} min ago"
