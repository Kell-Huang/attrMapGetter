"""Per-site cache for dataflow database-backed list names.

Rulebox parameters rendered from ``<select class="list-from-db" set="{id}">``
only carry the list id.  The dataflow frontend resolves the displayed name
through its own ``POST /action/get-columns`` endpoint, which returns every
list of the site in one JSON response (``blacklist`` section).

The id -> {name, deleted} mapping is cached per site under
``{out_dir}/cache/rulebox/lists/site_{site_id}.json`` and never expires:
it is reused until the cache is cleared, an explicit refresh is requested,
or a new id appears while live focus pages are being fetched.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import threading
import time
from pathlib import Path

import requests

from . import focus

CACHE_VERSION = 1
CACHE_VERSION_KEY = "__version__"
GET_COLUMNS_PATH = "/action/get-columns"

_TOKEN_INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_TOKEN_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_TAG_ATTR_RE = re.compile(
    r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*([\'"])(.*?)\2', re.DOTALL
)

# path key -> cached id -> {"name": str, "deleted": bool}
_memory: dict[str, dict[str, dict[str, object]]] = {}
_memory_lock = threading.Lock()

_site_locks_guard = threading.Lock()
_site_locks: dict[str, threading.RLock] = {}


def lists_cache_path(cache_dir: Path, site_id: str) -> Path:
    """Cache file holding every list name of one site."""
    return cache_dir / "lists" / f"site_{site_id}.json"


def _path_key(path: Path) -> str:
    """Stable memory/lock key (do not use Path.resolve on Windows)."""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _site_lock(path: Path) -> threading.RLock:
    key = _path_key(path)
    with _site_locks_guard:
        lock = _site_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _site_locks[key] = lock
        return lock


def _tmp_path(path: Path) -> Path:
    return path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )


def _copy_lists(
    mapping: dict[str, dict[str, object]],
) -> dict[str, dict[str, object]]:
    return {key: dict(value) for key, value in mapping.items()}


def _normalize_lists(raw: object) -> dict[str, dict[str, object]] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, dict[str, object]] = {}
    for key, item in raw.items():
        list_id = str(key or "").strip()
        if not list_id or not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        out[list_id] = {
            "name": name,
            "deleted": bool(item.get("deleted")),
        }
    return out


def load_lists(path: Path) -> dict[str, dict[str, object]] | None:
    """Read a cache file from disk (``None`` if missing/stale/corrupt)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if (
        not isinstance(raw, dict)
        or raw.get(CACHE_VERSION_KEY) != CACHE_VERSION
    ):
        return None
    return _normalize_lists(raw.get("lists"))


def save_lists(
    path: Path,
    site_id: str,
    lists: dict[str, dict[str, object]],
) -> None:
    """Atomically write the mapping and update the in-process cache."""
    payload = {
        CACHE_VERSION_KEY: CACHE_VERSION,
        "site_id": str(site_id),
        "fetched_at": time.time(),
        "lists": lists,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_path(path)
        try:
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            tmp.replace(path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    except OSError as exc:
        print(f"[WARN] cannot write rulebox lists cache {path}: {exc}")
    with _memory_lock:
        _memory[_path_key(path)] = _copy_lists(lists)


def get_cached_lists(
    path: Path,
) -> dict[str, dict[str, object]] | None:
    """Return the mapping from memory or disk (no network, no expiry)."""
    key = _path_key(path)
    with _memory_lock:
        cached = _memory.get(key)
        if cached is not None:
            return _copy_lists(cached)
    disk = load_lists(path)
    if disk is not None:
        with _memory_lock:
            _memory[key] = _copy_lists(disk)
    return disk


def reset_cache() -> None:
    """Drop the in-process mappings (called when the cache is cleared)."""
    with _memory_lock:
        _memory.clear()


def extract_csrf_token(html_text: str) -> str:
    """Find the Laravel CSRF token embedded in a focus page."""
    text = html_text or ""
    for pattern in (_TOKEN_INPUT_RE, _TOKEN_META_RE):
        for match in pattern.finditer(text):
            attrs: dict[str, str] = {}
            for name, _quote, value in _TAG_ATTR_RE.findall(match.group(0)):
                attrs.setdefault(name.lower(), html_lib.unescape(value))
            if pattern is _TOKEN_INPUT_RE:
                if attrs.get("id") == "_token" or attrs.get("name") == "_token":
                    token = (attrs.get("value") or "").strip()
                    if token:
                        return token
            elif attrs.get("name", "").lower() == "csrf-token":
                token = (attrs.get("content") or "").strip()
                if token:
                    return token
    return ""


def parse_get_columns(
    payload: object,
) -> dict[str, dict[str, object]] | None:
    """Extract id -> {name, deleted} from a get-columns response.

    Returns ``None`` when the response does not have the expected shape so
    callers do not cache malformed responses.
    """
    if not isinstance(payload, dict):
        return None
    if "blacklist" not in payload:
        return None
    raw = payload.get("blacklist")
    if not isinstance(raw, dict):
        return None
    return _normalize_lists(raw) or {}


def _warn(site_id: str, reason: str) -> None:
    print(f"[WARN] rulebox lists site/{site_id}: {reason}")


def _post_headers(token: str, referer_url: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer_url,
        "Origin": focus.FOCUS_HOST,
        "X-CSRF-TOKEN": token,
    }
    return headers


def _post_data(site_id: str, channel_id: str) -> dict[str, object]:
    return {
        "site_id": str(site_id),
        "export": str(channel_id),
        "mode": "channel",
        "col_source": 1,
        "col_intermediate": 1,
        "col_export": 0,
        "col_normalization": 1,
        "col_category_mapping": 1,
        "col_classification_mapping": 1,
        "col_blacklist": 1,
        "col_addesign": 1,
        "col_video": 0,
        "col_video_designer": 0,
    }


def _apply_cookie_snapshot(
    session,
    cookies: tuple[tuple[str, str, str, str], ...],
) -> None:
    for item in cookies or ():
        if len(item) != 4:
            continue
        name, value, domain, path = item
        try:
            session.cookies.set(
                str(name),
                str(value),
                domain=str(domain or ""),
                path=str(path or "/"),
            )
        except Exception:  # noqa: BLE001 - best-effort session replay
            continue


def fetch_lists(
    site_id: str,
    channel_id: str,
    token: str,
    referer_url: str,
    auth_file: Path,
    *,
    cookies: tuple[tuple[str, str, str, str], ...] = (),
    cancel_event: threading.Event | None = None,
) -> dict[str, dict[str, object]] | None:
    """Fetch every list of one site; ``None`` on failure (never raises)."""
    token = (token or "").strip()
    if not token:
        return None
    if not isinstance(auth_file, Path):
        auth_file = Path(auth_file)
    try:
        session = focus.SessionFactory(auth_file).new_session()
    except Exception as exc:  # noqa: BLE001
        _warn(site_id, f"{type(exc).__name__}: {exc}")
        return None
    _apply_cookie_snapshot(session, cookies)
    gate = focus.GATE
    try:
        if not gate.acquire(cancel_event):
            return None
        url = focus.FOCUS_HOST.rstrip("/") + GET_COLUMNS_PATH
        try:
            resp = session.post(
                url,
                data=_post_data(site_id, channel_id),
                headers=_post_headers(token, referer_url),
                timeout=focus.REQUEST_TIMEOUT,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            _warn(site_id, f"{type(exc).__name__}: {exc}")
            return None
        final_url = str(getattr(resp, "url", "") or url)
        if focus.AUTH_HOST and focus.AUTH_HOST in final_url:
            _warn(site_id, "session expired (login redirect)")
            return None
        status = int(getattr(resp, "status_code", 0) or 0)
        if status != 200:
            _warn(site_id, f"HTTP {status}")
            return None
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            _warn(site_id, f"invalid JSON: {exc}")
            return None
        mapping = parse_get_columns(payload)
        if mapping is None:
            _warn(site_id, "unexpected response (missing blacklist)")
            return None
        return mapping
    finally:
        close = getattr(session, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def ensure_lists(
    path: Path,
    site_id: str,
    *,
    channel_id: str,
    token: str,
    referer_url: str,
    auth_file: Path,
    refresh: bool = False,
    needed_ids: set[str] | frozenset[str] = frozenset(),
    cookies: tuple[tuple[str, str, str, str], ...] = (),
    cancel_event: threading.Event | None = None,
) -> dict[str, dict[str, object]] | None:
    """Return the site mapping, fetching only when required.

    Concurrent callers for the same site wait on a per-site lock, so a
    non-refresh lookup issues at most one HTTP request.  On failure, an
    existing cached mapping is still returned when available.
    """
    with _site_lock(path):
        existing = get_cached_lists(path)
        if existing is not None and not refresh:
            if not needed_ids or all(str(i) in existing for i in needed_ids):
                return existing
        fetched = fetch_lists(
            site_id,
            channel_id,
            token,
            referer_url,
            auth_file,
            cookies=cookies,
            cancel_event=cancel_event,
        )
        if fetched is not None:
            save_lists(path, site_id, fetched)
            return fetched
        return existing
