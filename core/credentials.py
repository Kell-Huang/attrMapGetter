from __future__ import annotations

import json
import re
from pathlib import Path

from .models import DATAFLOW_BASE_URL, DEFAULT_API_BASE_URL
from .settings import resolve_path, section


class CredentialsError(Exception):
    """Raised when the credentials file is missing or malformed."""


def load_credentials(
    path: Path | None = None,
) -> dict:
    """
    Load Productsup credentials.

    Expected file layout:

        {
          "productsup": {
            "token": "client_id:client_secret"
          }
        }

    Returns:
        {
          "token": str,
          "base_url": str,             # from settings.json hosts.api_base_url
          "dataflow_base_url": str,    # from settings.json hosts.dataflow_base_url
        }

    Only `token` is read from the credentials file. All hosts come from
    config/settings.json; legacy `base_url` / `dataflow_base_url` fields
    in older credentials files are ignored.
    """
    if path is None:
        path = resolve_path(section("paths")["credentials_file"])
    elif not isinstance(path, Path):
        path = Path(path)
    if not path.exists():
        raise CredentialsError(
            f"Credentials file not found: {path}. "
            'Expected format: {"productsup": {"token": "..."}}'
        )

    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise CredentialsError(f"Invalid JSON in {path}: {exc}") from exc
    except OSError as exc:
        raise CredentialsError(f"Cannot read {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise CredentialsError(f"{path} must contain a JSON object at the top level.")

    block = data.get("productsup")
    if block is None:
        raise CredentialsError(f"{path}: missing 'productsup' object.")
    if not isinstance(block, dict):
        raise CredentialsError(f"{path}: 'productsup' must be a JSON object.")

    # -- token ------------------------------------------------------------
    raw_token = block.get("token")
    if raw_token is None:
        raise CredentialsError(f"{path}: 'productsup.token' is missing.")
    if not isinstance(raw_token, str):
        raise CredentialsError(
            f"{path}: 'productsup.token' must be a string, "
            f"got {type(raw_token).__name__}."
        )
    token = raw_token.strip()
    if not token:
        raise CredentialsError(f"{path}: 'productsup.token' is empty.")

    # Hosts are centralized in config/settings.json; credentials.json is
    # secrets-only. Legacy URL fields in older files are intentionally ignored.
    return {
        "token": token,
        "base_url": DEFAULT_API_BASE_URL,
        "dataflow_base_url": DATAFLOW_BASE_URL,
    }


_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-]{8,}:[A-Za-z0-9_\-]{8,}")


def redact_token(text: str) -> str:
    """
    Mask any 'client_id:client_secret'-like substring that appears in
    logs or error messages. Safe to call on arbitrary text.
    """
    if not text:
        return text

    def _mask(match: "re.Match[str]") -> str:
        value = match.group(0)
        if len(value) <= 8:
            return value
        return f"{value[:4]}...{value[-4:]}"

    return _TOKEN_PATTERN.sub(_mask, text)
