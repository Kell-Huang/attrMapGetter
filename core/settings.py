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
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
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


@lru_cache(maxsize=1)
def get_settings() -> dict[str, Any]:
    """Return the cached settings dict."""
    return load_settings()


def reload_settings() -> dict[str, Any]:
    """Clear the cache and reload (mainly for tests)."""
    get_settings.cache_clear()
    return get_settings()


def section(name: str) -> dict[str, Any]:
    """Return one top-level section of the cached settings."""
    try:
        return get_settings()[name]
    except KeyError as exc:
        raise SettingsError(f"unknown settings section: {name!r}") from exc
