"""Persisted GUI state: options card values, window geometry and splitter.

State lives in an INI file referenced by ``paths.ui_state_file`` in
``config/settings.json`` (default ``config/ui_state.ini``), managed through
QSettings. The GUI restores the last used options and layout on launch and
saves them when the window closes. Every helper is best-effort: missing or
corrupt files fall back to defaults.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QByteArray, QSettings

from core.settings import resolve_path, section

DEFAULT_STATE_FILE = "config/ui_state.ini"


@dataclass
class UiState:
    """Snapshot of the Options card and window layout."""

    out_dir: str = ""
    refresh: bool = False
    # None means "not saved yet" so the settings.json default stays active.
    group_by_site: bool | None = None
    rulebox_enabled: bool = False
    rulebox_intermediate: bool = False
    rulebox_attrs: str = ""
    rulebox_attr_match: str = "exact"
    site_rule_mapping_only: bool = False
    active_only: bool = False
    geometry: QByteArray = field(default_factory=QByteArray)
    splitter_state: QByteArray = field(default_factory=QByteArray)


def ui_state_path() -> Path:
    raw = (section("paths").get("ui_state_file") or "").strip()
    return resolve_path(raw or DEFAULT_STATE_FILE)


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _as_bytes(value: object) -> QByteArray:
    if isinstance(value, QByteArray):
        return value
    if isinstance(value, (bytes, bytearray)):
        return QByteArray(bytes(value))
    return QByteArray()


def load_ui_state(path: Path | None = None) -> UiState:
    """Read saved GUI state; return defaults when absent or unreadable."""
    target = Path(path) if path is not None else ui_state_path()
    if not target.exists():
        return UiState()
    try:
        settings = QSettings(str(target), QSettings.Format.IniFormat)
        if settings.status() != QSettings.Status.NoError:
            return UiState()
        group_raw = settings.value("options/group_by_site", None)
        match_raw = str(
            settings.value("options/rulebox_attr_match", "exact") or ""
        ).strip().lower()
        return UiState(
            out_dir=str(settings.value("options/out_dir", "") or ""),
            refresh=_as_bool(settings.value("options/refresh", False)),
            group_by_site=(
                None if group_raw is None else _as_bool(group_raw, True)
            ),
            rulebox_enabled=_as_bool(
                settings.value("options/rulebox_enabled", False)
            ),
            rulebox_intermediate=_as_bool(
                settings.value("options/rulebox_intermediate", False)
            ),
            rulebox_attrs=str(
                settings.value("options/rulebox_attrs", "") or ""
            ),
            rulebox_attr_match="broad" if match_raw == "broad" else "exact",
            site_rule_mapping_only=_as_bool(
                settings.value("options/site_rule_mapping_only", False)
            ),
            active_only=_as_bool(
                settings.value("options/active_only", False)
            ),
            geometry=_as_bytes(settings.value("window/geometry")),
            splitter_state=_as_bytes(settings.value("window/splitter")),
        )
    except Exception:  # noqa: BLE001 - corrupt state must never block startup
        return UiState()


def save_ui_state(state: UiState, path: Path | None = None) -> None:
    """Persist GUI state to the INI file (creates parent directories)."""
    target = Path(path) if path is not None else ui_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    settings = QSettings(str(target), QSettings.Format.IniFormat)
    settings.setValue("options/out_dir", state.out_dir)
    settings.setValue("options/refresh", bool(state.refresh))
    if state.group_by_site is not None:
        settings.setValue("options/group_by_site", bool(state.group_by_site))
    settings.setValue("options/rulebox_enabled", bool(state.rulebox_enabled))
    settings.setValue(
        "options/rulebox_intermediate", bool(state.rulebox_intermediate)
    )
    settings.setValue("options/rulebox_attrs", state.rulebox_attrs)
    settings.setValue("options/rulebox_attr_match", state.rulebox_attr_match)
    settings.setValue(
        "options/site_rule_mapping_only", bool(state.site_rule_mapping_only)
    )
    settings.setValue("options/active_only", bool(state.active_only))
    if not state.geometry.isEmpty():
        settings.setValue("window/geometry", state.geometry)
    if not state.splitter_state.isEmpty():
        settings.setValue("window/splitter", state.splitter_state)
    settings.sync()
