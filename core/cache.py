"""Inspect and clear the caches written under an output directory.

Cache layout (see ``core.models.PipelineOptions``):

    {out_dir}/html/             overview slimedit HTML per channel
    {out_dir}/cache/twig/       Twig template focus pages (intermediate/export)
    {out_dir}/cache/rulebox/    rulebox focus pages and empty-result sidecars

Reports under ``{out_dir}/reports`` are never touched by this module.
"""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class CacheCategory:
    key: str
    label: str
    description: str


CACHE_CATEGORIES: tuple[CacheCategory, ...] = (
    CacheCategory(
        "html",
        "Overview HTML",
        "Cached slimedit overview pages (slimedit_{channel_id}.txt).",
    ),
    CacheCategory(
        "twig",
        "Twig cache",
        "Twig template focus page results (intermediate and export).",
    ),
    CacheCategory(
        "rulebox",
        "Rulebox cache",
        "Rulebox focus page results, cached empty results and per-site "
        "database list names (intermediate, export and lists).",
    ),
)

_BY_KEY = {category.key: category for category in CACHE_CATEGORIES}


@dataclass
class CacheStats:
    """File count and size of one cache category."""

    key: str
    label: str
    path: Path
    exists: bool
    files: int
    bytes: int


@dataclass
class ClearResult:
    """Outcome of clearing one cache category."""

    key: str
    label: str
    path: Path
    files: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def cache_category(key: str) -> CacheCategory:
    """Return the category metadata for ``key`` (raises ValueError)."""
    try:
        return _BY_KEY[key]
    except KeyError as exc:
        raise ValueError(f"unknown cache category: {key!r}") from exc


def cache_path(out_dir: Path | str, key: str) -> Path:
    """Directory holding one cache category for ``out_dir``."""
    cache_category(key)
    base = out_dir if isinstance(out_dir, Path) else Path(out_dir)
    if key == "html":
        return base / "html"
    return base / "cache" / key


def _measure(path: Path) -> tuple[int, int, bool]:
    """Return (file_count, total_bytes, exists) for a cache directory."""
    try:
        is_dir = path.is_dir()
    except OSError:
        is_dir = False
    if not is_dir:
        return 0, 0, False
    files = 0
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                info = (Path(root) / name).stat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            files += 1
            total += info.st_size
    return files, total, True


def cache_stats(out_dir: Path | str, key: str) -> CacheStats:
    """Measure one cache category (missing directory reports zeros)."""
    category = cache_category(key)
    path = cache_path(out_dir, key)
    files, size, exists = _measure(path)
    return CacheStats(
        key=category.key,
        label=category.label,
        path=path,
        exists=exists,
        files=files,
        bytes=size,
    )


def all_cache_stats(out_dir: Path | str) -> list[CacheStats]:
    """Measure every cache category in display order."""
    return [cache_stats(out_dir, category.key) for category in CACHE_CATEGORIES]


def clear_caches(
    out_dir: Path | str, keys: list[str] | tuple[str, ...] | None = None
) -> list[ClearResult]:
    """Delete the contents of the selected cache directories.

    The category directories themselves are kept (recreated on the next
    run anyway) and unrelated files are never touched. Errors while
    deleting individual entries are collected per category instead of
    aborting; the removed file count/size reflects what is actually gone.
    Clearing the rulebox cache also drops the in-process negative cache so
    "empty result" markers do not survive the deletion.
    """
    selected = (
        [category.key for category in CACHE_CATEGORIES]
        if keys is None
        else list(keys)
    )
    results: list[ClearResult] = []
    for key in selected:
        category = cache_category(key)
        path = cache_path(out_dir, key)
        before_files, before_bytes, exists = _measure(path)
        result = ClearResult(key=category.key, label=category.label, path=path)
        if exists:
            try:
                entries = sorted(path.iterdir())
            except OSError as exc:
                entries = []
                result.errors.append(f"{path.name}: {exc}")
            for entry in entries:
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                except OSError as exc:
                    result.errors.append(f"{entry.name}: {exc}")
        after_files, after_bytes, _exists = _measure(path)
        result.files = max(0, before_files - after_files)
        result.bytes = max(0, before_bytes - after_bytes)
        results.append(result)

    if any(result.key == "rulebox" for result in results):
        try:
            from . import rulebox

            rulebox.reset_negative_cache()
        except Exception:  # noqa: BLE001 - cache clearing must still succeed
            pass
        try:
            from . import rulebox_lists

            rulebox_lists.reset_cache()
        except Exception:  # noqa: BLE001 - cache clearing must still succeed
            pass
    return results


def format_size(num_bytes: int) -> str:
    """Human-readable byte size (e.g. ``0 B``, ``12.3 KB``, ``4.5 MB``)."""
    size = float(max(0, int(num_bytes)))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"  # pragma: no cover - loop always returns
