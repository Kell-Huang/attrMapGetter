"""Shared helpers for the offline unit tests."""

from __future__ import annotations

from pathlib import Path

from core.models import Selection

DATAFLOW_HOST = "https://dataflow.productsup.com"


def make_selection(
    channel_id: str = "500",
    *,
    site_id: str = "100",
    project_id: str = "proj",
    project_name: str = "Project",
    site_name: str = "Site",
    channel_name: str = "Channel",
) -> Selection:
    return Selection(
        project_id=project_id,
        project_name=project_name,
        site_id=site_id,
        site_name=site_name,
        channel_id=channel_id,
        channel_name=channel_name,
        dataflow_url=(
            f"{DATAFLOW_HOST}/data-flow/site/{site_id}/export/{channel_id}"
        ),
    )


def overview_url_for(selection: Selection) -> str:
    return (
        f"{DATAFLOW_HOST}/index/overview/site/{selection.site_id}"
        f"/channel/{selection.channel_id}"
    )


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
