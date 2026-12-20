"""
Central settings loader for config/settings.json.

All operational tunables live in one JSON file grouped by purpose:
    hosts       Productsup hostnames / referer
    endpoints   URL path templates and the default login URL
    http        timeouts, politeness delays, worker counts, retry policy
    paths       config / auth / output / style file locations
    login       login state-machine limits
    validation  HTML marker names that identify a valid dataflow page
    report      report file / sheet names and timestamp format

Override the config file location with the ATTRMAPGETTER_CONFIG
environment variable (absolute or cwd-relative path).

``reload_settings()`` re-reads the file at runtime (used by the GUI's
Reload config button): the new file is validated before anything is
replaced, and modules that cache values derived from settings register a
zero-argument callback through ``on_reload`` so they re-derive those
values for subsequent runs.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.json"
ENV_VAR = "ATTRMAPGETTER_CONFIG"

_REQUIRED_SECTIONS = (
    "hosts",
    "endpoints",
    "http",
    "paths",
    "login",
    "validation",
    "report",
)


class SettingsError(Exception):
    """Raised when settings.json is missing, unreadable or malformed."""


def settings_path() -> Path:
    raw = (os.environ.get(ENV_VAR) or "").strip()
    return Path(raw) if raw else DEFAULT_SETTINGS_PATH


def resolve_path(value: str | Path) -> Path:
    """
    Resolve a configured path relative to the project root.

    Paths in settings.json (``paths.*``) are independent of the process
    working directory, so launching the app from another directory still
    finds the auth/credentials files and writes output in the expected
    place. Absolute paths are returned unchanged.
    """
    path = value if isinstance(value, Path) else Path(str(value))
    return path if path.is_absolute() else PROJECT_ROOT / path


def load_settings(path: Path | str | None = None) -> dict[str, Any]:
    """Read and validate the settings file. Never returns a cached value."""
    target = Path(path) if path is not None else settings_path()
    if not target.exists():
        raise SettingsError(f"Settings file not found: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SettingsError(f"Invalid JSON in {target}: {exc}") from exc
    except OSError as exc:
        raise SettingsError(f"Cannot read {target}: {exc}") from exc

    if not isinstance(data, dict):
        raise SettingsError(f"{target} must contain a JSON object at the top level.")
    missing = [name for name in _REQUIRED_SECTIONS if not isinstance(data.get(name), dict)]
    if missing:
        raise SettingsError(
            f"{target}: missing or non-object section(s): {', '.join(missing)}"
        )
    return data


_settings_cache: dict[str, Any] | None = None
_settings_lock = threading.RLock()
_reload_callbacks: list[Callable[[], None]] = []


def get_settings() -> dict[str, Any]:
    """Return the cached settings dict."""
    global _settings_cache
    if _settings_cache is None:
        with _settings_lock:
            if _settings_cache is None:
                _settings_cache = load_settings()
    return _settings_cache


def on_reload(callback: Callable[[], None]) -> Callable[[], None]:
    """Register a callback that re-derives module values after a reload.

    Callbacks must rebuild their values from ``section(...)`` (the new
    settings are already installed) and use the previous values as
    fallbacks for keys missing from the new file, so a minimal settings
    file keeps the current runtime values intact.
    """
    _reload_callbacks.append(callback)
    return callback


def _run_reload_callbacks() -> None:
    for callback in list(_reload_callbacks):
        callback()


def reload_settings() -> dict[str, Any]:
    """Reload the settings file at runtime and refresh registered modules.

    The new file is parsed and validated first. If it is unreadable or
    malformed (or a derived value is invalid), the previous settings stay
    active and SettingsError is raised; the swap is atomic for callers.
    """
    global _settings_cache
    new_data = load_settings()
    with _settings_lock:
        old_data = _settings_cache
        _settings_cache = new_data
        try:
            _run_reload_callbacks()
        except Exception as exc:  # noqa: BLE001
            _settings_cache = old_data
            try:
                _run_reload_callbacks()
            except Exception:  # noqa: BLE001 - restoring old values is best-effort
                _settings_cache = None
            raise SettingsError(f"Invalid settings values: {exc}") from exc
    return new_data


def snapshot_settings() -> dict[str, Any]:
    """Deep copy of the active settings (safe to compare after a reload)."""
    return copy.deepcopy(get_settings())


def settings_diff(
    old: Any, new: Any, prefix: str = ""
) -> list[str]:
    """Return dotted paths of keys whose values differ between two dicts."""
    changes: list[str] = []
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new), key=str):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in old or key not in new:
                changes.append(path)
            else:
                changes.extend(settings_diff(old[key], new[key], path))
    elif old != new:
        changes.append(prefix)
    return changes


def section(name: str) -> dict[str, Any]:
    """Return one top-level section of the cached settings."""
    try:
        return get_settings()[name]
    except KeyError as exc:
        raise SettingsError(f"unknown settings section: {name!r}") from exc
