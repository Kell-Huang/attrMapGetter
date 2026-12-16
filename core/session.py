"""Session file helpers (auth cookies saved as pu_auth.json)."""

from __future__ import annotations

from pathlib import Path

from .models import DEFAULT_AUTH_FILE


def session_exists(auth_file: Path = DEFAULT_AUTH_FILE) -> bool:
    """True when the auth file exists and is non-empty."""
    try:
        return auth_file.exists() and auth_file.stat().st_size > 0
    except OSError:
        return False


def remove_session(auth_file: Path = DEFAULT_AUTH_FILE) -> None:
    """Delete the auth file if present. Best-effort."""
    try:
        if auth_file.exists():
            auth_file.unlink()
    except OSError:
        pass
