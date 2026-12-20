"""
Twig reference resolution for Text Template rules.

A Text Template rule stores Twig code in a ``<textarea name="template">``.
The variables it references do not appear as connections in the dataflow
graph, so the parsed rows never contain them. This module fetches the
per-attribute focus page, extracts the Twig code, works out which of the
referenced names are real attributes, and appends supplementary rows to the
channel's row list so those references show up in the report and take part in
the Allow Column Filter evaluation.

Stage rules (business requirement):
    intermediate Text Template -> may only reference IMPORT attributes
    export       Text Template -> may only reference INTERMEDIATE attributes

The module is deliberately additive: it never mutates the rows produced by
core.parser, and a failure here must never fail the channel.
"""

from __future__ import annotations

import html as htmllib
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import focus
from .models import ChannelResult, PipelineOptions

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Focus URL constants and fetching live in core.focus (shared with rulebox).
FOCUS_HOST = focus.FOCUS_HOST
FOCUS_INTERMEDIATE = focus.FOCUS_INTERMEDIATE
FOCUS_EXPORT = focus.FOCUS_EXPORT
STAGE_INTERMEDIATE = focus.STAGE_INTERMEDIATE
STAGE_EXPORT = focus.STAGE_EXPORT

# Platform-provided Twig variable that is only available when the column is
# already connected; it is not an attribute and must never become a row.
BUILTIN_VARS = frozenset({"currentValue"})

PLACEHOLDER = "[Column not defined]"
MISSING_SOURCE = "Missing Source"

# Bump when the cache JSON layout changes; older files are ignored and the
# affected focus pages are re-fetched automatically.
CACHE_VERSION = 1
CACHE_VERSION_KEY = "__version__"

_TEXT_TEMPLATE_RE = re.compile(r"text\s+template", re.IGNORECASE)
_TEXTAREA_RE = re.compile(
    r'<textarea\b'
    r'(?:[^>"\']|"[^"]*"|\'[^\']*\')*'
    r'\bname="template"'
    r'(?:[^>"\']|"[^"]*"|\'[^\']*\')*'
    r'>(.*?)</textarea\s*>',
    re.DOTALL | re.IGNORECASE,
)
_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TwigTarget:
    """One focus page to fetch."""

    stage: str          # STAGE_INTERMEDIATE | STAGE_EXPORT
    attr: str           # attribute name as it appears in the report
    url_id: str         # attribute name (intermediate) or field id (export)

    @property
    def key(self) -> tuple[str, str]:
        return (self.stage, self.attr)


class TwigError(Exception):
    """Raised only for setup problems (missing auth file)."""


# ---------------------------------------------------------------------------
# Target discovery
# ---------------------------------------------------------------------------


def collect_targets(
    rows: list[list[str]],
    html_text: str,
) -> list[TwigTarget]:
    """
    Find every attribute whose intermediate or export rules mention a Text
    Template, and resolve the identifier its focus page needs.

    Export attributes are addressed by field id, which only exists in the raw
    HTML, so ``html_text`` is required for the export stage.
    """
    inter_attrs: list[str] = []
    export_attrs: list[str] = []

    for row in rows:
        inter_rule = _cell(row, 1)
        inter_attr = _cell(row, 2)
        # 4-column rows have no export columns: [Import, Rule, Intermediate,
        # Data Source]. Export cells only exist on 6-column rows.
        has_export = len(row) >= 5
        export_rule = _cell(row, 3) if has_export else ""
        export_attr = _cell(row, 4) if has_export else ""

        if inter_attr and _TEXT_TEMPLATE_RE.search(inter_rule or ""):
            if inter_attr not in inter_attrs:
                inter_attrs.append(inter_attr)
        if export_attr and _TEXT_TEMPLATE_RE.search(export_rule or ""):
            if export_attr not in export_attrs:
                export_attrs.append(export_attr)

    field_by_name = _export_field_ids(html_text)

    targets: list[TwigTarget] = []
    for attr in inter_attrs:
        targets.append(TwigTarget(STAGE_INTERMEDIATE, attr, attr))
    for attr in export_attrs:
        field = field_by_name.get(attr)
        if field is None:
            # Without a field id the export focus page cannot be addressed;
            # skip rather than guess a URL that would silently render the
            # overview page.
            print(f"[WARN] twig: no export field id for {attr!r}, skipped")
            continue
        targets.append(TwigTarget(STAGE_EXPORT, attr, field))
    return targets


def has_text_template(rows: list[list[str]] | None) -> bool:
    """
    True when any row carries a Text Template rule.

    Used by the UI to annotate the row count shown right after parsing: the
    twig rows are appended later, so that figure does not include them.
    """
    if not rows:
        return False
    for row in rows:
        if _TEXT_TEMPLATE_RE.search(_cell(row, 1)) or (
            len(row) >= 5 and _TEXT_TEMPLATE_RE.search(_cell(row, 3))
        ):
            return True
    return False


def _export_field_ids(html_text: str) -> dict[str, str]:
    """Map export attribute name -> field id, from the overview HTML."""
    return focus.export_field_ids(html_text)


# ---------------------------------------------------------------------------
# Twig code extraction
# ---------------------------------------------------------------------------


def extract_templates(html_text: str) -> list[str]:
    """
    Return the non-empty Twig templates on a focus page.

    A focus page embeds the whole rule library, whose template textareas are
    empty; only the applied rule boxes carry content. Filtering on non-empty
    values therefore isolates the templates we care about.
    """
    out: list[str] = []
    for m in _TEXTAREA_RE.finditer(html_text):
        value = htmllib.unescape(m.group(1)).strip()
        if value:
            out.append(value)
    return out


def extract_refs(templates: Iterable[str]) -> set[str]:
    """
    Candidate attribute references inside Twig code.

    Comments are dropped and every identifier is collected; string literal
    contents are not treated specially because the attribute names they may
    carry (``attribute(_context, "x")``, ``fromField("x")``) are covered by
    the identifier scan of the surrounding call. Names that are not real
    attributes (filters, keywords, function names) are filtered out later by
    intersecting with the known attribute sets, so no keyword list is needed.
    """
    tokens: set[str] = set()
    for text in templates:
        cleaned = _COMMENT_RE.sub(" ", text)
        for m in _TOKEN_RE.finditer(cleaned):
            token = m.group(0)
            if token in BUILTIN_VARS:
                continue
            tokens.add(token)
    return tokens


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def fetch_all(
    targets: list[TwigTarget],
    site_id: str,
    channel_id: str,
    auth_file: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> dict[tuple[str, str], list[str]]:
    """Fetch every target with a small thread pool; failures are skipped."""
    if not targets:
        return {}

    focus_targets = [
        focus.FocusTarget(t.stage, t.attr, t.url_id) for t in targets
    ]
    try:
        pages = focus.fetch_pages(
            focus_targets,
            site_id,
            channel_id,
            auth_file,
            cancel_event=cancel_event,
        )
    except focus.FocusError as exc:
        raise TwigError(str(exc)) from exc

    found: dict[tuple[str, str], list[str]] = {}
    for page in pages:
        if page.error:
            print(f"[WARN] twig {page.target.stage}/{page.target.attr}: {page.error}")
            continue
        templates = extract_templates(page.html or "")
        found[(page.target.stage, page.target.attr)] = templates
    return found


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def intermediate_cache_path(cache_dir: Path, site_id: str) -> Path:
    """Site-level cache for intermediate-stage templates."""
    return cache_dir / "intermediate" / f"site_{site_id}.json"


def export_cache_path(cache_dir: Path, channel_id: str) -> Path:
    """Per-channel cache for export-stage templates."""
    return cache_dir / "export" / f"{channel_id}.json"


def cache_path(cache_dir: Path, stage: str, scope_id: str) -> Path:
    """
    Cache path for one stage.

    Intermediate templates are shared by every channel on a site; export
    templates stay per-channel because export columns / field ids are
    channel-specific.
    """
    if stage == STAGE_INTERMEDIATE:
        return intermediate_cache_path(cache_dir, scope_id)
    if stage == STAGE_EXPORT:
        return export_cache_path(cache_dir, scope_id)
    raise ValueError(f"unknown twig cache stage: {stage!r}")


def cache_is_current(path: Path) -> bool:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(raw, dict) and raw.get(CACHE_VERSION_KEY) == CACHE_VERSION


def load_cache(path: Path) -> dict[tuple[str, str], list[str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(raw, dict) or raw.get(CACHE_VERSION_KEY) != CACHE_VERSION:
        return {}
    out: dict[tuple[str, str], list[str]] = {}
    for stage, mapping in raw.items():
        if stage == CACHE_VERSION_KEY or not isinstance(mapping, dict):
            continue
        for attr, templates in mapping.items():
            if isinstance(templates, list):
                out[(str(stage), str(attr))] = [str(t) for t in templates]
    return out


def save_cache(path: Path, data: dict[tuple[str, str], list[str]]) -> None:
    payload: dict[str, object] = {CACHE_VERSION_KEY: CACHE_VERSION}
    grouped: dict[str, dict[str, list[str]]] = {}
    for (stage, attr), templates in data.items():
        grouped.setdefault(stage, {})[attr] = templates
    payload.update(grouped)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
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
        print(f"[WARN] cannot write twig cache {path}: {exc}")


_cache_locks_guard = threading.Lock()
_cache_locks: dict[str, threading.Lock] = {}


def _cache_lock(path: Path) -> threading.Lock:
    # Avoid Path.resolve(): on Windows 8.3 short paths (e.g. RUNNER~1)
    # resolve differently before/after the parent directory exists, which
    # would split one cache file across two locks.
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _cache_locks_guard:
        lock = _cache_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _cache_locks[key] = lock
        return lock


def update_cache(path: Path, updates: dict[tuple[str, str], list[str]]) -> None:
    """Merge updates into a shared cache file under a per-file lock."""
    if not updates:
        return
    with _cache_lock(path):
        merged = load_cache(path)
        merged.update(updates)
        save_cache(path, merged)


def clear_cache(path: Path) -> None:
    """Reset a cache file to an empty current-version payload under its lock."""
    with _cache_lock(path):
        save_cache(path, {})


# ---------------------------------------------------------------------------
# Row augmentation
# ---------------------------------------------------------------------------


@dataclass
class AugmentResult:
    rows: list[list[str]]
    twig_indexes: set[int]

    @property
    def added(self) -> int:
        return len(self.twig_indexes)


def _cell(row: list[str], index: int) -> str:
    if index >= len(row):
        return ""
    return (row[index] or "").strip()


def _build_indexes(rows: list[list[str]]):
    import_set: set[str] = set()
    inter_set: set[str] = set()
    export_set: set[str] = set()
    source_of: dict[str, str] = {}
    existing: set[tuple[str, str]] = set()
    existing_export: set[tuple[str, str, str]] = set()

    for row in rows:
        imp = _cell(row, 0)
        inter = _cell(row, 2)
        has_export = len(row) >= 5
        exp = _cell(row, 4) if has_export else ""
        # 4-column layout: [Import, Rule, Intermediate, Data Source].
        src = _cell(row, 5) if has_export else _cell(row, 3)

        if imp and imp != PLACEHOLDER:
            import_set.add(imp)
            if imp not in source_of and src:
                source_of[imp] = src
        if inter:
            inter_set.add(inter)
        if exp:
            export_set.add(exp)
        if imp and inter:
            existing.add((imp, inter))
            if exp:
                existing_export.add((imp, inter, exp))

    return import_set, inter_set, export_set, source_of, existing, existing_export


def augment_rows(
    rows: list[list[str]],
    templates: dict[tuple[str, str], list[str]],
) -> AugmentResult:
    """
    Append supplementary rows for Twig references.

    Insertion point: directly after the first row of the attribute that owns
    the template, so a channel's rows stay grouped.
    """
    if not templates:
        return AugmentResult(list(rows), set())

    (
        import_set,
        inter_set,
        _export_set,
        source_of,
        existing,
        existing_export,
    ) = _build_indexes(rows)

    pending_inter: dict[str, list[list[str]]] = {}
    pending_export: dict[str, list[list[str]]] = {}

    for (stage, attr), texts in sorted(templates.items()):
        refs = extract_refs(texts)
        if not refs:
            continue

        if stage == STAGE_INTERMEDIATE:
            # Business rule: an intermediate template may only reference
            # import attributes. Anything else (keywords, filters, names
            # from another stage) is not a valid dependency and is skipped.
            base = [r for r in rows if _cell(r, 2) == attr]
            if not base:
                continue
            rule_text = base[0][1] if len(base[0]) > 1 else ""
            has_export_rows = any(len(r) >= 5 for r in base)
            if has_export_rows:
                pairs = sorted(
                    {(_cell(r, 3), _cell(r, 4)) for r in base if _cell(r, 4)}
                ) or [("", "")]
            else:
                pairs = [("", "")]

            generated: list[list[str]] = []
            for ref in sorted(refs):
                if ref == attr or ref not in import_set:
                    continue
                if (ref, attr) in existing:
                    continue
                source = source_of.get(ref) or MISSING_SOURCE
                for export_rule, export_attr in pairs:
                    if has_export_rows:
                        generated.append(
                            [ref, rule_text, attr, export_rule, export_attr, source]
                        )
                    else:
                        generated.append([ref, rule_text, attr, source])
                existing.add((ref, attr))
            if generated:
                pending_inter[attr] = generated

        else:  # STAGE_EXPORT
            # Business rule: an export template may only reference
            # intermediate attributes.
            base = [r for r in rows if _cell(r, 4) == attr]
            if not base:
                continue
            export_rule = _cell(base[0], 3)

            generated = []
            for ref in sorted(refs):
                if ref == attr or ref not in inter_set:
                    continue
                import_rows = [r for r in rows if _cell(r, 2) == ref and _cell(r, 0)]
                if not import_rows:
                    # The intermediate exists but has no import connection, so
                    # there is no import dependency to add.
                    continue
                for src_row in import_rows:
                    imp = _cell(src_row, 0)
                    if not imp or (imp, ref, attr) in existing_export:
                        continue
                    generated.append(
                        [
                            imp,
                            src_row[1] if len(src_row) > 1 else "",
                            ref,
                            export_rule,
                            attr,
                            _cell(src_row, 5),
                        ]
                    )
                    existing_export.add((imp, ref, attr))
            if generated:
                pending_export[attr] = generated

    if not pending_inter and not pending_export:
        return AugmentResult(list(rows), set())

    out: list[list[str]] = []
    twig_indexes: set[int] = set()
    emitted_inter: set[str] = set()
    emitted_export: set[str] = set()

    for row in rows:
        out.append(row)

        inter = _cell(row, 2)
        if inter in pending_inter and inter not in emitted_inter:
            emitted_inter.add(inter)
            for new_row in pending_inter[inter]:
                out.append(new_row)
                twig_indexes.add(len(out) - 1)

        exp = _cell(row, 4)
        if exp in pending_export and exp not in emitted_export:
            emitted_export.add(exp)
            for new_row in pending_export[exp]:
                out.append(new_row)
                twig_indexes.add(len(out) - 1)

    return AugmentResult(out, twig_indexes)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _read_html(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        print(f"[WARN] twig: cannot read {path}: {exc}")
        return ""


def apply_one(
    result: ChannelResult,
    opts: PipelineOptions,
    auth_file: Path,
    cancel_event: threading.Event | None = None,
    *,
    refreshed_sites: set[str] | None = None,
) -> None:
    """
    Enrich a single ChannelResult in place.

    Never raises: any failure leaves the result untouched so the channel still
    produces a normal report.

    `refreshed_sites`, when supplied by the caller, is shared across calls in
    one run so --refresh clears each site's intermediate cache only once and
    later channels reuse the freshly fetched templates.
    """
    if result.error is not None or not result.rows:
        return
    if _is_cancelled(cancel_event):
        return

    try:
        rows = result.rows

        # The export field-id map needs the raw HTML, but only export-stage
        # templates require it; avoid a 3 MB read when nothing needs it.
        needs_export = any(
            len(r) >= 5 and _TEXT_TEMPLATE_RE.search(_cell(r, 3)) for r in rows
        )
        html_text = _read_html(result.html_path) if needs_export else ""

        targets = collect_targets(rows, html_text)
        if not targets:
            return

        sel = result.selection
        wanted = {t.key for t in targets}
        inter_path = intermediate_cache_path(opts.twig_cache_dir, sel.site_id)
        export_path = export_cache_path(opts.twig_cache_dir, sel.channel_id)
        inter_targets = [t for t in targets if t.stage == STAGE_INTERMEDIATE]

        inter_cache: dict[tuple[str, str], list[str]] = {}
        if inter_targets:
            refresh_site = opts.refresh and (
                refreshed_sites is None or sel.site_id not in refreshed_sites
            )
            if refresh_site:
                if refreshed_sites is not None:
                    refreshed_sites.add(sel.site_id)
                    clear_cache(inter_path)
            else:
                inter_cache = load_cache(inter_path)

        export_cache = {} if opts.refresh else load_cache(export_path)

        cached: dict[tuple[str, str], list[str]] = {}
        cached.update(
            {k: v for k, v in inter_cache.items() if k[0] == STAGE_INTERMEDIATE}
        )
        cached.update(
            {k: v for k, v in export_cache.items() if k[0] == STAGE_EXPORT}
        )
        templates = {k: v for k, v in cached.items() if k in wanted}

        missing = [t for t in targets if t.key not in templates]
        if missing:
            fetched = fetch_all(
                missing,
                sel.site_id,
                sel.channel_id,
                auth_file,
                cancel_event=cancel_event,
            )
            usable: dict[tuple[str, str], list[str]] = {}
            for key, values in fetched.items():
                if values:
                    usable[key] = values
                else:
                    print(
                        f"[WARN] twig {key[0]}/{key[1]}: no template content "
                        f"parsed; not cached"
                    )
            if usable:
                templates.update(usable)
                inter_updates = {
                    k: v for k, v in usable.items() if k[0] == STAGE_INTERMEDIATE
                }
                export_updates = {
                    k: v for k, v in usable.items() if k[0] == STAGE_EXPORT
                }
                if inter_updates:
                    update_cache(inter_path, inter_updates)
                if export_updates:
                    update_cache(export_path, export_updates)

        if not templates:
            return

        augmented = augment_rows(rows, templates)
        if augmented.added:
            result.rows = augmented.rows
            result.twig_rows = augmented.twig_indexes
            print(
                f"[INFO] twig: +{augmented.added} row(s) for "
                f"{result.selection.channel_name}"
            )
    except Exception as exc:  # noqa: BLE001
        print(
            f"[WARN] twig enrichment skipped for "
            f"{result.selection.channel_name}: {type(exc).__name__}: {exc}"
        )


@dataclass
class _TwigPlan:
    """Per-channel Twig resolution state collected before the batch fetch."""

    result: ChannelResult
    targets: list[TwigTarget]
    templates: dict[tuple[str, str], list[str]]
    inter_path: Path
    export_path: Path


def apply_many(
    results: list[ChannelResult],
    opts: PipelineOptions,
    auth_file: Path,
    cancel_event: threading.Event | None = None,
) -> None:
    """
    Enrich several ChannelResults in one batch.

    Targets and cache hits are planned for every result first; all missing
    focus pages are then fetched in a single heterogeneous
    ``focus.fetch_requests`` batch (sharing the request gate and session
    pool) instead of one call per channel. Intermediate focus pages are
    shared per site (requested once, cached per site), export pages stay
    per channel. Never raises: failures leave affected channels untouched.
    """
    if not results or _is_cancelled(cancel_event):
        return

    plans: list[_TwigPlan] = []
    for result in results:
        if _is_cancelled(cancel_event):
            return
        if result.error is not None or not result.rows:
            continue
        try:
            rows = result.rows
            needs_export = any(
                len(r) >= 5 and _TEXT_TEMPLATE_RE.search(_cell(r, 3))
                for r in rows
            )
            html_text = _read_html(result.html_path) if needs_export else ""
            targets = collect_targets(rows, html_text)
        except Exception as exc:  # noqa: BLE001
            print(
                f"[WARN] twig enrichment skipped for "
                f"{result.selection.channel_name}: "
                f"{type(exc).__name__}: {exc}"
            )
            continue
        if not targets:
            continue
        sel = result.selection
        plans.append(
            _TwigPlan(
                result=result,
                targets=targets,
                templates={},
                inter_path=intermediate_cache_path(
                    opts.twig_cache_dir, sel.site_id
                ),
                export_path=export_cache_path(
                    opts.twig_cache_dir, sel.channel_id
                ),
            )
        )
    if not plans:
        return

    inter_cache_by_site: dict[str, dict[tuple[str, str], list[str]]] = {}
    refreshed_sites: set[str] = set()

    for plan in plans:
        sel = plan.result.selection
        inter_targets = [
            t for t in plan.targets if t.stage == STAGE_INTERMEDIATE
        ]
        inter_cache: dict[tuple[str, str], list[str]] = {}
        if inter_targets:
            cached = inter_cache_by_site.get(sel.site_id)
            if cached is None:
                if opts.refresh and sel.site_id not in refreshed_sites:
                    refreshed_sites.add(sel.site_id)
                    clear_cache(plan.inter_path)
                    cached = {}
                else:
                    cached = load_cache(plan.inter_path)
                inter_cache_by_site[sel.site_id] = cached
            inter_cache = cached
        export_cache = {} if opts.refresh else load_cache(plan.export_path)
        wanted = {t.key for t in plan.targets}
        plan.templates = {
            k: v
            for k, v in inter_cache.items()
            if k[0] == STAGE_INTERMEDIATE and k in wanted
        }
        plan.templates.update(
            {
                k: v
                for k, v in export_cache.items()
                if k[0] == STAGE_EXPORT and k in wanted
            }
        )

    requests: list[focus.FocusRequest] = []
    seen_requests: set[tuple[str, str, tuple[str, str]]] = set()
    if _is_cancelled(cancel_event):
        return
    for plan in plans:
        sel = plan.result.selection
        for target in plan.targets:
            if target.key in plan.templates:
                continue
            if target.stage == STAGE_INTERMEDIATE:
                scope = ("intermediate", sel.site_id, target.key)
            else:
                scope = ("export", sel.channel_id, target.key)
            if scope in seen_requests:
                continue
            seen_requests.add(scope)
            requests.append(
                focus.FocusRequest(
                    focus.FocusTarget(
                        target.stage, target.attr, target.url_id
                    ),
                    sel.site_id,
                    sel.channel_id,
                )
            )

    usable_inter: dict[str, dict[tuple[str, str], list[str]]] = {}
    usable_export: dict[str, dict[tuple[str, str], list[str]]] = {}
    if requests:
        try:
            pages = focus.fetch_requests(
                requests,
                auth_file,
                cancel_event=cancel_event,
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"[WARN] twig batch fetch failed: "
                f"{type(exc).__name__}: {exc}"
            )
            pages = []
        for request, page in zip(requests, pages):
            key = (request.target.stage, request.target.attr)
            if page.error:
                if page.error != "cancelled":
                    print(f"[WARN] twig {key[0]}/{key[1]}: {page.error}")
                continue
            templates = extract_templates(page.html or "")
            if not templates:
                print(
                    f"[WARN] twig {key[0]}/{key[1]}: no template content "
                    f"parsed; not cached"
                )
                continue
            if request.target.stage == STAGE_INTERMEDIATE:
                usable_inter.setdefault(request.site_id, {})[key] = templates
            else:
                usable_export.setdefault(request.channel_id, {})[key] = (
                    templates
                )

    for site_id, updates in usable_inter.items():
        update_cache(
            intermediate_cache_path(opts.twig_cache_dir, site_id), updates
        )
        inter_cache_by_site.setdefault(site_id, {}).update(updates)
    for channel_id, updates in usable_export.items():
        update_cache(
            export_cache_path(opts.twig_cache_dir, channel_id), updates
        )

    for plan in plans:
        sel = plan.result.selection
        wanted = {t.key for t in plan.targets}
        if usable_inter:
            for key, values in usable_inter.get(sel.site_id, {}).items():
                if key in wanted:
                    plan.templates[key] = values
        if usable_export:
            for key, values in usable_export.get(sel.channel_id, {}).items():
                if key in wanted:
                    plan.templates[key] = values
        if not plan.templates:
            continue
        try:
            augmented = augment_rows(plan.result.rows, plan.templates)
            if augmented.added:
                plan.result.rows = augmented.rows
                plan.result.twig_rows = augmented.twig_indexes
                print(
                    f"[INFO] twig: +{augmented.added} row(s) for "
                    f"{sel.channel_name}"
                )
        except Exception as exc:  # noqa: BLE001
            print(
                f"[WARN] twig enrichment skipped for {sel.channel_name}: "
                f"{type(exc).__name__}: {exc}"
            )
