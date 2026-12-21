from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .settings import on_reload, resolve_path, section

if TYPE_CHECKING:
    from .connections import ConnectionMap

_hosts = section("hosts")
_paths = section("paths")
_pipeline = section("http")["pipeline"]
_report = section("report")

# REST API host (config/settings.json hosts.api_base_url).
DEFAULT_API_BASE_URL = str(_hosts["api_base_url"]).rstrip("/")

# Dataflow page host (config/settings.json hosts.dataflow_base_url).
# The host that pu_auth.json cookies belong to.
DATAFLOW_BASE_URL = str(_hosts["dataflow_base_url"]).rstrip("/")

# Default cookie storage file written by the login flow.
DEFAULT_AUTH_FILE = resolve_path(_paths["auth_file"])


def api_base_url() -> str:
    """Current Platform API base URL (re-read from settings on each call)."""
    return str(section("hosts")["api_base_url"]).rstrip("/")


def dataflow_base_url() -> str:
    """Current Dataflow base URL (re-read from settings on each call)."""
    return str(section("hosts")["dataflow_base_url"]).rstrip("/")


def default_auth_file() -> Path:
    """Current pu_auth.json path (re-read from settings on each call)."""
    return resolve_path(section("paths")["auth_file"])


def _refresh_from_settings() -> None:
    """Re-derive the compatibility constants after ``settings.reload_settings``."""
    global _hosts, _paths, _pipeline, _report
    global DEFAULT_API_BASE_URL, DATAFLOW_BASE_URL, DEFAULT_AUTH_FILE
    _hosts = section("hosts")
    _paths = section("paths")
    _pipeline = section("http").get("pipeline", {})
    _report = section("report")
    DEFAULT_API_BASE_URL = str(
        _hosts.get("api_base_url", DEFAULT_API_BASE_URL)
    ).rstrip("/")
    DATAFLOW_BASE_URL = str(
        _hosts.get("dataflow_base_url", DATAFLOW_BASE_URL)
    ).rstrip("/")
    DEFAULT_AUTH_FILE = resolve_path(
        _paths.get("auth_file", str(DEFAULT_AUTH_FILE))
    )


on_reload(_refresh_from_settings)

# ChannelResult.error value used for channels skipped because the run was
# cancelled (fetcher / parser / writer share the same string).
CANCELLED_ERROR = "ERROR: cancelled"


def make_dataflow_url(
    site_id: str,
    channel_id: str,
    dataflow_base_url: str | None = None,
) -> str:
    """
    Build the slimedit dataflow URL for a (site, channel) pair.

    `dataflow_base_url` is the *dataflow* host (see DATAFLOW_BASE_URL),
    NOT the API host. When None, DATAFLOW_BASE_URL is used.
    """
    base = (dataflow_base_url or DATAFLOW_BASE_URL).rstrip("/")
    return f"{base}/data-flow/site/{site_id}/export/{channel_id}"


# ---------------------------------------------------------------------------
# API-layer entities (immutable)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Project:
    id: str
    name: str


@dataclass(frozen=True)
class Site:
    id: str
    title: str
    project_id: str


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    site_id: str
    site_name: str
    project_id: str
    project_name: str
    url: str
    fmt: str  # "csv" | "xml"
    active: bool = True

    def to_selection(self, dataflow_base_url: str) -> "Selection":
        """
        Convert this channel into a fetchable Selection.

        `dataflow_base_url` must be the *dataflow* host, not the API
        host. See DATAFLOW_BASE_URL.
        """
        return Selection(
            project_id=self.project_id,
            project_name=self.project_name,
            site_id=self.site_id,
            site_name=self.site_name,
            channel_id=self.id,
            channel_name=self.name,
            dataflow_url=make_dataflow_url(self.site_id, self.id, dataflow_base_url),
            feed_url=self.url or "",
        )


# ---------------------------------------------------------------------------
# Pipeline entities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Selection:
    """A single (project, site, channel) triple ready to be fetched."""

    project_id: str
    project_name: str
    site_id: str
    site_name: str
    channel_id: str
    channel_name: str
    dataflow_url: str
    # Feed destination URL (Channel.url); shown in the site-level
    # "link" column of the Site Rule Mapping Only report.
    feed_url: str = ""


@dataclass
class ChannelResult:
    """
    Outcome of running the pipeline on one Selection.

    `selection` is immutable after construction; the other fields are
    filled progressively by the pipeline:
        fetch  -> html_path or error
        parse  -> rows, has_export, or error
    """

    selection: Selection
    html_path: Path | None = None
    rows: list[list[str]] | None = None
    has_export: bool = False
    error: str | None = None
    # Indexes into `rows` that were added by core.twig (Text Template
    # references). Empty when the channel has no Text Template rules.
    twig_rows: set[int] = field(default_factory=set)
    # Applied rulebox details from core.rulebox (empty when not requested).
    ruleboxes: list = field(default_factory=list)
    # Main/Sub/Warning connection links parsed from the overview HTML
    # (core.connections.ConnectionMap). None when unavailable.
    connections: "ConnectionMap | None" = None
    # (stage, attribute-lower) targets whose rulebox detail page was
    # confirmed to contain no ruleboxes; the reporter marks their incoming
    # connections as "Error Connection".
    empty_ruleboxes: set[tuple[str, str]] = field(default_factory=set)

    def __setattr__(self, name: str, value: object) -> None:
        # Guard: selection must not be replaced after construction.
        if name == "selection" and "selection" in self.__dict__:
            raise AttributeError(
                "ChannelResult.selection is immutable after construction"
            )
        super().__setattr__(name, value)

    @property
    def succeeded(self) -> bool:
        return self.error is None and self.rows is not None

    @property
    def cancelled(self) -> bool:
        """True when this channel was skipped because the run was cancelled."""
        return self.error == CANCELLED_ERROR


@dataclass
class PipelineOptions:
    """Runtime options for core.pipeline.run()."""

    out_dir: Path = field(
        default_factory=lambda: resolve_path(section("paths")["out_dir"])
    )
    refresh: bool = False
    max_retries: int = field(
        default_factory=lambda: int(
            section("http").get("pipeline", {}).get("max_retries", 1)
        )
    )
    retry_wait: float = field(
        default_factory=lambda: float(
            section("http").get("pipeline", {}).get("retry_wait", 2.0)
        )
    )
    # Parallel parse worker processes. 0 = automatic (CPU count capped at
    # MAX_AUTO_PARSE_WORKERS), 1 = serial (also used for fewer than 3 pages).
    parse_workers: int = field(
        default_factory=lambda: int(
            section("http").get("pipeline", {}).get("parse_workers", 0) or 0
        )
    )
    # Resolve Text Template Twig references (adds focus-page requests).
    twig_enabled: bool = True
    # Rulebox detail retrieval. Empty tuple = disabled. Values are subsets
    # of ("export", "intermediate"); non-empty rulebox_attrs limits which
    # attribute names are fetched (empty = all attributes with ruleboxes).
    # rulebox_attr_match: "exact" (case-insensitive full name) or "broad"
    # (case-insensitive substring match).
    rulebox_stages: tuple[str, ...] = ()
    rulebox_attrs: tuple[str, ...] = ()
    rulebox_attr_match: str = "exact"
    # When True (default), per-channel reports go into
    # reports/{project}/{site}/; when False, reports/{project}/.
    group_by_site: bool = field(
        default_factory=lambda: bool(section("report").get("group_by_site", True))
    )
    # Selection filter carried from the GUI/CLI channel pickers: when True,
    # inactive channels are hidden in the picker and excluded from the run.
    # core.pipeline.run() itself does not read this field.
    active_only: bool = False
    # Report mode chosen in the GUI ("Site Rule Mapping Only"): when True,
    # report writing switches to one site-level 7-column mapping workbook
    # instead of per-channel reports (see core.site_mapping). The normal
    # report path is untouched when this is False.
    site_rule_mapping_only: bool = False

    @property
    def html_dir(self) -> Path:
        """Where slimedit_{channel_id}.txt cache files live."""
        return self.out_dir / "html"

    @property
    def twig_cache_dir(self) -> Path:
        """Twig cache root (intermediate per site, export per channel)."""
        return self.out_dir / "cache" / "twig"

    @property
    def rulebox_cache_dir(self) -> Path:
        """Where rulebox detail caches live (separate from Twig)."""
        return self.out_dir / "cache" / "rulebox"

    @property
    def report_dir(self) -> Path:
        """Where per-channel .xlsx reports and _errors.xlsx are written."""
        return self.out_dir / "reports"
