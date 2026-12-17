"""
Applied rulebox detail retrieval.

For each selected channel, fetch the focus page of attributes that actually
have ruleboxes and extract every applied rulebox together with its metadata
(paused state, segments, scheduling) and parameter values.

Stages:
    export       -> focus page /ef/{field}/focus/export (exports the report
                    attribute list; only attributes with a rule column)
    intermediate -> focus page /if/{attr}/focus/intermediate

Focus pages are fetched through core.focus (shared with core.twig). Results
are cached separately from Twig under output/cache/rulebox/.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import threading
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import focus
from .focus import STAGE_EXPORT, STAGE_INTERMEDIATE
from .models import ChannelResult, PipelineOptions

PLACEHOLDER = "[Column not defined]"

# Bump when RuleBox gains fields that existing cached JSON does not carry;
# old cache files are treated as missing and re-fetched automatically.
# v3: description extraction now preserves literal escaped angle brackets
#     (e.g. "< br />") and is scoped to the card's title-bar.
CACHE_VERSION = 3
CACHE_VERSION_KEY = "__version__"

# Applied rulebox metadata ---------------------------------------------------

_PAUSED_TOKENS = frozenset({"paused", "disabled", "box-paused", "box-disabled"})
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_TEXTAREA_RE = re.compile(
    r'(<textarea\b(?:[^>"\']|"[^"]*"|\'[^\']*\')*>)(.*?)(</textarea\s*>)',
    re.DOTALL | re.IGNORECASE,
)
_TITLE_LI_RE = re.compile(
    r'<li\b[^>]*\bclass="[^"]*\bdataflow-column-title\b[^"]*"[^>]*>(.*?)</li\s*>',
    re.DOTALL | re.IGNORECASE,
)
_LABEL_RE = re.compile(r"<label\b([^>]*)>(.*?)</label\s*>", re.DOTALL | re.IGNORECASE)
_ATTR_RE = re.compile(
    r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*([\'"])(.*?)\2', re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")
_TITLE_BAR_OPEN_RE = re.compile(
    r'<div\b[^>]*\bclass="[^"]*\btitle-bar\b[^"]*"[^>]*>', re.IGNORECASE
)
_FORM_OPEN_RE = re.compile(
    r'<div\b[^>]*\bclass="[^"]*\bform\b[^"]*"[^>]*>', re.IGNORECASE
)
_TOOLTIP_RAW_RE = re.compile(r'data-original-title="([^"]*)"', re.IGNORECASE)
_UL_OPEN_RE = re.compile(r'<ul\b[^>]*\bid="(?P<id>[^"]+)"[^>]*>', re.IGNORECASE)
_UL_TAG_RE = re.compile(r"<ul\b|</ul\s*>", re.IGNORECASE)
_LI_TAG_RE = re.compile(r"<li\b[^>]*>|</li\s*>", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuleBoxParam:
    label: str
    name: str
    kind: str
    value: str
    options: tuple[str, ...] = ()


@dataclass
class RuleBox:
    stage: str
    attribute: str
    order: int
    box_id: str
    pid: str
    title: str
    paused: bool
    segments: tuple[str, ...]
    schedule: str
    tags: tuple[str, ...]
    groups: tuple[str, ...]
    params: tuple[RuleBoxParam, ...]
    # Display title (Title Case, from the card's i18n key) and the
    # description shown under the title (tooltip). `title` remains the
    # raw data-title identifier.
    display_title: str = ""
    description: str = ""

    def to_dict(self) -> dict:
        return {
            "stage": self.stage,
            "attribute": self.attribute,
            "order": self.order,
            "box_id": self.box_id,
            "pid": self.pid,
            "title": self.title,
            "display_title": self.display_title,
            "description": self.description,
            "paused": self.paused,
            "segments": list(self.segments),
            "schedule": self.schedule,
            "tags": list(self.tags),
            "groups": list(self.groups),
            "params": [
                {
                    "label": p.label,
                    "name": p.name,
                    "kind": p.kind,
                    "value": p.value,
                    "options": list(p.options),
                }
                for p in self.params
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RuleBox | None":
        if not isinstance(data, dict):
            return None
        params: list[RuleBoxParam] = []
        for raw in data.get("params") or []:
            if not isinstance(raw, dict):
                continue
            params.append(
                RuleBoxParam(
                    label=str(raw.get("label") or ""),
                    name=str(raw.get("name") or ""),
                    kind=str(raw.get("kind") or "text"),
                    value=str(raw.get("value") or ""),
                    options=tuple(str(o) for o in (raw.get("options") or [])),
                )
            )
        try:
            order = int(data.get("order") or 0)
        except (TypeError, ValueError):
            order = 0
        return cls(
            stage=str(data.get("stage") or ""),
            attribute=str(data.get("attribute") or ""),
            order=order,
            box_id=str(data.get("box_id") or ""),
            pid=str(data.get("pid") or ""),
            title=str(data.get("title") or ""),
            paused=bool(data.get("paused")),
            segments=tuple(str(s) for s in (data.get("segments") or [])),
            schedule=str(data.get("schedule") or ""),
            tags=tuple(str(s) for s in (data.get("tags") or [])),
            groups=tuple(str(s) for s in (data.get("groups") or [])),
            params=tuple(params),
            display_title=str(data.get("display_title") or ""),
            description=str(data.get("description") or ""),
        )


# ---------------------------------------------------------------------------
# Tiny HTML helpers
# ---------------------------------------------------------------------------


def _parse_attrs(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(text):
        key = m.group(1).lower()
        if key not in out:
            out[key] = html_lib.unescape(m.group(3))
    return out


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _text_only(fragment: str) -> str:
    return _norm_text(html_lib.unescape(_TAG_RE.sub(" ", fragment)))


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text")

    def __init__(
        self,
        tag: str,
        attrs: dict[str, str] | None = None,
        parent: "_Node | None" = None,
        text: str = "",
    ) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[_Node] = []
        self.parent = parent
        self.text = text

    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    def iter(self) -> Iterable["_Node"]:
        yield self
        for child in self.children:
            yield from child.iter()

    def text_content(self) -> str:
        if self.tag == "#text":
            return self.text
        return "".join(child.text_content() for child in self.children)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _Node(tag, a, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _Node(tag, a, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(_Node("#text", parent=self.stack[-1], text=data))


def _escape_textareas(html_text: str) -> str:
    """Make raw textarea contents safe for HTMLParser while keeping value."""

    def repl(match: re.Match[str]) -> str:
        inner = html_lib.unescape(match.group(2))
        return match.group(1) + html_lib.escape(inner, quote=False) + match.group(3)

    return _TEXTAREA_RE.sub(repl, html_text)


def _parse_fragment(fragment: str) -> _Node:
    builder = _TreeBuilder()
    builder.feed(_escape_textareas(fragment))
    builder.close()
    return builder.root


# ---------------------------------------------------------------------------
# Focus page structure
# ---------------------------------------------------------------------------


def _extract_uls(html_text: str, ul_id: str) -> list[tuple[int, str]]:
    """Return (start offset, outer HTML) for every <ul id=...> occurrence."""
    out: list[tuple[int, str]] = []
    for match in _UL_OPEN_RE.finditer(html_text):
        if match.group("id") != ul_id:
            continue
        start = match.start()
        if out and start < out[-1][0] + len(out[-1][1]):
            continue
        depth = 0
        end = len(html_text)
        for tag in _UL_TAG_RE.finditer(html_text, start):
            if tag.group(0).startswith("</"):
                depth -= 1
                if depth == 0:
                    end = tag.end()
                    break
            else:
                depth += 1
        out.append((start, html_text[start:end]))
    return out


def _extract_ul(html_text: str, ul_id: str) -> tuple[int, str] | None:
    """Return (start offset, outer HTML) of the first <ul id=...>."""
    found = _extract_uls(html_text, ul_id)
    return found[0] if found else None


def _has_rulebox_list(html_text: str) -> bool:
    """True when the page contains at least one rulebox list container."""
    return (
        'id="dataflow-ul-input"' in html_text
        or 'id="dataflow-ul-output"' in html_text
    )


def _top_level_lis(ul_html: str) -> list[str]:
    out: list[str] = []
    depth = 0
    start: int | None = None
    for m in _LI_TAG_RE.finditer(ul_html):
        token = m.group(0)
        if token.startswith("</"):
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    out.append(ul_html[start : m.end()])
                    start = None
        else:
            if depth == 0:
                start = m.start()
            depth += 1
    return out


def _is_box_li(li_html: str) -> bool:
    end = li_html.find(">")
    if end < 0:
        return False
    attrs = _parse_attrs(li_html[: end + 1])
    return "box" in attrs.get("class", "").split() and bool(attrs.get("box", "").strip())


def _parse_column_titles(html_text: str) -> list[dict]:
    titles: list[dict] = []
    for m in _TITLE_LI_RE.finditer(html_text):
        inner = m.group(1)
        label_key = ""
        rest = inner
        lm = _LABEL_RE.search(inner)
        if lm:
            label_attrs = _parse_attrs(lm.group(1))
            label_key = (label_attrs.get("data-i18n-key") or "").strip()
            rest = inner[: lm.start()] + inner[lm.end() :]
        titles.append(
            {
                "pos": m.start(),
                "key": label_key,
                "name": _text_only(rest),
            }
        )
    return titles


def _stage_from_title_key(key: str) -> str | None:
    k = (key or "").strip().lower()
    if "intermediate" in k:
        return STAGE_INTERMEDIATE
    if "export" in k:
        return STAGE_EXPORT
    return None


# ---------------------------------------------------------------------------
# Rulebox parsing
# ---------------------------------------------------------------------------


def _split_csv(value: str) -> tuple[str, ...]:
    return tuple(
        part.strip() for part in (value or "").split(",") if part.strip()
    )


def _parse_segments(li: _Node) -> tuple[str, ...]:
    container = next(
        (
            n
            for n in li.iter()
            if n.tag != "#text" and "segments-container" in n.classes()
        ),
        None,
    )
    if container is None:
        return ()
    out: list[str] = []
    for n in container.iter():
        if n.tag == "#text" or "segment" not in n.classes():
            continue
        sid = (n.attrs.get("data-segment-id") or "").strip()
        label = _norm_text(n.text_content()) or (
            n.attrs.get("data-i18n-key") or ""
        ).strip()
        if not label:
            label = f"segment#{sid}" if sid else "segment"
        if label not in out:
            out.append(label)
    return tuple(out)


def _first_text(node: _Node, tag: str) -> str:
    for n in node.iter():
        if n.tag == tag:
            text = _norm_text(n.text_content())
            if text:
                return text
    return ""


def _input_value(node: _Node, name: str) -> str:
    for n in node.iter():
        if n.tag == "input" and (n.attrs.get("name") or "") == name:
            return (n.attrs.get("value") or "").strip()
    return ""


def _parse_schedule(li: _Node) -> str:
    container = next(
        (
            n
            for n in li.iter()
            if n.tag != "#text" and "box-scheduling-container" in n.classes()
        ),
        None,
    )
    scope = container if container is not None else li
    checked = ""
    for n in scope.iter():
        if (
            n.tag == "input"
            and "box-scheduling" in n.classes()
            and "checked" in n.attrs
        ):
            checked = (n.attrs.get("value") or "").strip()
            break
    if not checked or checked == "always_execute":
        return "Always execute"

    timezone = _first_text(scope, "i") if container is not None else ""
    if checked == "define_dates":
        parts: list[str] = []
        if timezone:
            parts.append(f"timezone: {timezone}")
        dates_node = next(
            (
                n
                for n in scope.iter()
                if n.tag != "#text" and "box-scheduling-dates" in n.classes()
            ),
            None,
        )
        if dates_node is not None:
            values = [
                (n.attrs.get("value") or "").strip()
                for n in dates_node.iter()
                if n.tag == "input" and (n.attrs.get("value") or "").strip()
            ]
            text = _norm_text(dates_node.text_content())
            if text:
                values.append(text)
            if values:
                parts.append("dates: " + "; ".join(dict.fromkeys(values)))
        suffix = f" [{'; '.join(parts)}]" if parts else ""
        return f"Execute on specific days{suffix}"

    if checked == "define_range":
        parts = []
        if timezone:
            parts.append(f"timezone: {timezone}")
        start = _input_value(scope, "box-scheduling-range-start")
        end = _input_value(scope, "box-scheduling-range-end")
        if start:
            parts.append(f"start: {start}")
        if end:
            parts.append(f"end: {end}")
        weekdays: list[str] = []
        for n in scope.iter():
            if n.tag != "button" or "data-weekday" not in n.attrs:
                continue
            cls = n.classes()
            if any(c in cls for c in ("active", "btn-primary", "selected")):
                label = _norm_text(n.text_content()) or n.attrs.get("data-weekday", "")
                if label and label not in weekdays:
                    weekdays.append(label)
        if weekdays:
            parts.append("weekdays: " + ", ".join(weekdays))
        suffix = f" [{'; '.join(parts)}]" if parts else ""
        return f"Execute between two dates{suffix}"

    return checked


def _label_text(node: _Node) -> str:
    """Text of a form cell, ignoring any embedded form controls/options."""
    if node.tag == "#text":
        return node.text
    if node.tag in ("input", "select", "textarea", "option", "button"):
        return ""
    return " ".join(_label_text(child) for child in node.children)


def _contains(ancestor: _Node, node: _Node) -> bool:
    cur: _Node | None = node
    while cur is not None:
        if cur is ancestor:
            return True
        cur = cur.parent
    return False


def _control_label(ctrl: _Node, form: _Node) -> str:
    parent = ctrl.parent
    while parent is not None and parent is not form:
        if parent.tag == "tr":
            labels: list[str] = []
            for cell in parent.children:
                if cell.tag not in ("td", "th"):
                    continue
                if _contains(cell, ctrl):
                    continue
                text = _norm_text(_label_text(cell))
                if text:
                    labels.append(text)
            if labels:
                return " / ".join(labels)
            break
        parent = parent.parent
    return ""


def _parse_params(li: _Node) -> tuple[RuleBoxParam, ...]:
    form = next(
        (
            n
            for n in li.iter()
            if n.tag == "div" and "form" in n.classes()
        ),
        None,
    )
    if form is None:
        return ()

    params: list[RuleBoxParam] = []
    for node in form.iter():
        if node.tag not in ("input", "select", "textarea"):
            continue
        name = (node.attrs.get("name") or "").strip()
        if not name:
            continue

        options: tuple[str, ...] = ()
        if node.tag == "select":
            kind = "select"
            raw_options: list[tuple[str, str, bool]] = []
            for opt in node.iter():
                if opt.tag != "option":
                    continue
                text = _norm_text(opt.text_content())
                oval = opt.attrs.get("value")
                ovalue = oval if oval is not None else text
                label = text or ovalue
                raw_options.append((ovalue, label, "selected" in opt.attrs))
            if "set" in node.attrs:
                raw_value = node.attrs.get("set") or ""
            else:
                selected = next((o for o in raw_options if o[2]), None)
                raw_value = (
                    selected[0]
                    if selected is not None
                    else (raw_options[0][0] if raw_options else "")
                )
            value = next(
                (label for val, label, _ in raw_options if val == raw_value),
                raw_value,
            )
            options = tuple(label for _, label, _ in raw_options)
        elif node.tag == "textarea":
            kind = "textarea"
            raw_text = node.text_content()
            value = raw_text.strip("\r\n") if raw_text else node.attrs.get("value", "")
        else:
            kind = (node.attrs.get("type") or "text").strip().lower()
            if kind in ("checkbox", "radio"):
                checked = "checked" in node.attrs or (
                    node.attrs.get("set", "").strip().lower() in ("1", "true", "on")
                )
                value = "true" if checked else "false"
            else:
                value = node.attrs.get("value", "")

        params.append(
            RuleBoxParam(
                label=_control_label(node, form).rstrip(": ").strip(),
                name=name,
                kind=kind,
                value=value,
                options=options,
            )
        )
    return tuple(params)


def _clean_tooltip(value: str) -> str:
    """
    Plain text from a raw tooltip attribute value.

    Real markup tags (e.g. ``<strong>``) are stripped *before* decoding
    entities, so literal escaped angle brackets such as
    ``&lt; br /&gt;`` survive as visible text instead of looking like tags.
    """
    text = _TAG_RE.sub("", value or "")
    return _norm_text(html_lib.unescape(text))


def _display_title(li: _Node) -> str:
    """Title Case title shown on the frontend card (title-bar i18n key)."""
    for n in li.iter():
        if n.tag == "#text" or "title" not in n.classes():
            continue
        for child in n.iter():
            if child.tag == "#text":
                continue
            key = (child.attrs.get("data-i18n-key") or "").strip()
            if key:
                return _norm_text(html_lib.unescape(key))
    return ""


def _raw_title_bar(li_html: str) -> str:
    """Raw HTML of the card's title-bar (empty when not present)."""
    match = _TITLE_BAR_OPEN_RE.search(li_html or "")
    if match is None:
        return ""
    end = len(li_html)
    form = _FORM_OPEN_RE.search(li_html, match.end())
    if form is not None:
        end = form.start()
    return li_html[match.end() : end]


def _description(li_html: str, li: _Node) -> str:
    """
    Description shown under the title (tooltip text on the title-bar).

    Reads the raw attribute from the title-bar markup first so escaped
    literal angle brackets are not confused with real HTML tags. Falls back
    to the parsed title-bar DOM and finally the help-text i18n key.
    """
    title_bar_html = _raw_title_bar(li_html)
    if title_bar_html:
        match = _TOOLTIP_RAW_RE.search(title_bar_html)
        if match is not None:
            cleaned = _clean_tooltip(match.group(1))
            if cleaned:
                return cleaned

    title_bar = next(
        (
            n
            for n in li.iter()
            if n.tag != "#text" and "title-bar" in n.classes()
        ),
        None,
    )
    if title_bar is not None:
        for n in title_bar.iter():
            if n.tag == "#text":
                continue
            original = (n.attrs.get("data-original-title") or "").strip()
            if original:
                cleaned = _clean_tooltip(original)
                if cleaned:
                    return cleaned

    for n in li.iter():
        if n.tag != "#text" and "help-text" in n.classes():
            key = (n.attrs.get("data-i18n-key") or "").strip()
            if key:
                return _clean_tooltip(key)
    return ""


def _parse_box(li_html: str, stage: str, attribute: str, order: int) -> RuleBox | None:
    root = _parse_fragment(li_html)
    li = next((n for n in root.iter() if n.tag == "li"), None)
    if li is None:
        return None
    attrs = li.attrs
    box_id = (attrs.get("box") or "").strip()
    if not box_id:
        return None
    classes = li.classes()
    paused = any(token in _PAUSED_TOKENS for token in classes)
    return RuleBox(
        stage=stage,
        attribute=attribute,
        order=order,
        box_id=box_id,
        pid=(attrs.get("data-pid") or "").strip(),
        title=(attrs.get("data-title") or "").strip(),
        paused=paused,
        segments=_parse_segments(li),
        schedule=_parse_schedule(li),
        tags=_split_csv(attrs.get("tags", "")),
        groups=_split_csv(attrs.get("groups", "")),
        params=_parse_params(li),
        display_title=_display_title(li),
        description=_description(li_html, li),
    )


def parse_focus_page(
    html_text: str,
    *,
    fallback_stage: str | None = None,
    fallback_attr: str | None = None,
) -> list[RuleBox]:
    """
    Parse every applied rulebox on a focus page.

    The sidebar lists the dependency chain (Source Column -> Intermediate
    Column -> Export Column). Applied boxes in ``#dataflow-ul-input`` belong
    to the intermediate stage and target the Intermediate Column title that
    follows; boxes in ``#dataflow-ul-output`` belong to the export stage and
    target the Export Column title that follows.
    """
    titles = _parse_column_titles(html_text)
    boxes: list[RuleBox] = []

    for ul_id, default_stage in (
        ("dataflow-ul-input", STAGE_INTERMEDIATE),
        ("dataflow-ul-output", STAGE_EXPORT),
    ):
        # A page may repeat the list id when it carries several columns; map
        # each list independently to the column title that follows it.
        for start, ul_html in _extract_uls(html_text, ul_id):
            next_title = next((t for t in titles if t["pos"] > start), None)
            stage = default_stage
            attribute = ""
            if next_title is not None:
                mapped = _stage_from_title_key(next_title["key"])
                if mapped is not None:
                    stage = mapped
                attribute = next_title["name"]
            if not attribute and fallback_attr and stage == fallback_stage:
                attribute = fallback_attr

            order = 0
            for li_html in _top_level_lis(ul_html):
                if not _is_box_li(li_html):
                    continue
                order += 1
                box = _parse_box(li_html, stage, attribute, order)
                if box is not None:
                    boxes.append(box)
    return boxes


# ---------------------------------------------------------------------------
# Target discovery
# ---------------------------------------------------------------------------


ATTR_MATCH_EXACT = "exact"
ATTR_MATCH_BROAD = "broad"


def _attr_matcher(
    attrs: Iterable[str] | None, match: str
) -> Callable[[str], bool] | None:
    """Build an attribute-name predicate; None means "accept everything"."""
    tokens = [
        a.strip().lower() for a in (attrs or ()) if a and str(a).strip()
    ]
    if not tokens:
        return None
    if (match or ATTR_MATCH_EXACT).strip().lower() == ATTR_MATCH_BROAD:
        return lambda name: any(t in name.lower() for t in tokens)
    allow = set(tokens)
    return lambda name: name.lower() in allow


def collect_targets(
    rows: list[list[str]],
    html_text: str,
    stages: Sequence[str],
    attrs: Iterable[str] | None = None,
    match: str = ATTR_MATCH_EXACT,
) -> list[focus.FocusTarget]:
    """
    Find attributes that carry ruleboxes for the requested stages.

    Attributes whose rule column is empty have no applied ruleboxes and are
    skipped, so no focus page request is made for them. When `attrs` is
    non-empty, only attributes whose name matches are kept: "exact" compares
    the full name case-insensitively, "broad" matches any case-insensitive
    substring.
    """
    wanted_stages = [
        s for s in stages if s in (STAGE_EXPORT, STAGE_INTERMEDIATE)
    ]
    allowed = _attr_matcher(attrs, match)

    def is_allowed(name: str) -> bool:
        return allowed is None or allowed(name)

    targets: list[focus.FocusTarget] = []
    seen: set[tuple[str, str]] = set()

    if STAGE_EXPORT in wanted_stages:
        field_map = focus.export_field_ids(html_text) if html_text else {}
        for row in rows:
            if len(row) < 5:
                continue
            attr = (row[4] or "").strip()
            rule = (row[3] or "").strip()
            if not attr or not rule or attr == PLACEHOLDER:
                continue
            if not is_allowed(attr):
                continue
            key = (STAGE_EXPORT, attr)
            if key in seen:
                continue
            field = field_map.get(attr)
            if not field:
                print(f"[WARN] rulebox: no export field id for {attr!r}, skipped")
                seen.add(key)
                continue
            seen.add(key)
            targets.append(focus.FocusTarget(STAGE_EXPORT, attr, field))

    if STAGE_INTERMEDIATE in wanted_stages:
        for row in rows:
            if len(row) < 3:
                continue
            attr = (row[2] or "").strip()
            rule = (row[1] or "").strip()
            if not attr or not rule or attr == PLACEHOLDER:
                continue
            if not is_allowed(attr):
                continue
            key = (STAGE_INTERMEDIATE, attr)
            if key in seen:
                continue
            seen.add(key)
            targets.append(focus.FocusTarget(STAGE_INTERMEDIATE, attr, attr))

    return targets


def row_position_map(rows: list[list[str]] | None) -> dict[tuple[str, str], int]:
    """
    First main-table row index for each (stage, attribute) pair.

    Uses the same row/rule column conditions as collect_targets so report
    ordering follows the main sheet top-to-bottom. Attributes are matched
    case-insensitively.
    """
    out: dict[tuple[str, str], int] = {}
    for idx, row in enumerate(rows or []):
        if len(row) >= 5:
            attr = (row[4] or "").strip()
            rule = (row[3] or "").strip()
            if attr and rule and attr != PLACEHOLDER:
                out.setdefault((STAGE_EXPORT, attr.lower()), idx)
        if len(row) >= 3:
            attr = (row[2] or "").strip()
            rule = (row[1] or "").strip()
            if attr and rule and attr != PLACEHOLDER:
                out.setdefault((STAGE_INTERMEDIATE, attr.lower()), idx)
    return out


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def export_cache_path(cache_dir: Path, channel_id: str) -> Path:
    return cache_dir / "export" / f"{channel_id}.json"


def intermediate_cache_path(cache_dir: Path, site_id: str) -> Path:
    return cache_dir / "intermediate" / f"site_{site_id}.json"


def cache_is_current(path: Path) -> bool:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(raw, dict) and raw.get(CACHE_VERSION_KEY) == CACHE_VERSION


def load_cache(path: Path) -> dict[str, list[RuleBox]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, list[RuleBox]] = {}
    if not isinstance(raw, dict):
        return out
    for attr, items in raw.items():
        if not isinstance(items, list):
            continue
        boxes: list[RuleBox] = []
        for item in items:
            box = RuleBox.from_dict(item)
            if box is not None:
                boxes.append(box)
        out[str(attr)] = boxes
    return out


def save_cache(path: Path, data: dict[str, list[RuleBox]]) -> None:
    payload: dict[str, object] = {CACHE_VERSION_KEY: CACHE_VERSION}
    for attr, boxes in data.items():
        payload[attr] = [box.to_dict() for box in boxes]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        tmp.replace(path)
    except OSError as exc:
        print(f"[WARN] cannot write rulebox cache {path}: {exc}")


_cache_locks_guard = threading.Lock()
_cache_locks: dict[str, threading.Lock] = {}


def _cache_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _cache_locks_guard:
        lock = _cache_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _cache_locks[key] = lock
        return lock


def update_cache(path: Path, updates: dict[str, list[RuleBox]]) -> None:
    """
    Merge updates into a shared cache file under a per-file lock.

    Used for the per-site intermediate cache, which several channels in the
    same run may write to concurrently.
    """
    if not updates:
        return
    with _cache_lock(path):
        merged = load_cache(path) if cache_is_current(path) else {}
        merged.update(updates)
        save_cache(path, merged)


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
        print(f"[WARN] rulebox: cannot read {path}: {exc}")
        return ""


def _with_attr(box: RuleBox, attr: str) -> RuleBox:
    if box.attribute == attr:
        return box
    return RuleBox(
        stage=box.stage,
        attribute=attr,
        order=box.order,
        box_id=box.box_id,
        pid=box.pid,
        title=box.title,
        paused=box.paused,
        segments=box.segments,
        schedule=box.schedule,
        tags=box.tags,
        groups=box.groups,
        params=box.params,
        display_title=box.display_title,
        description=box.description,
    )


def _boxes_for_target(
    parsed: list[RuleBox], stage: str, target_attr: str
) -> list[RuleBox]:
    """Boxes of one stage belonging to target_attr (case-insensitive)."""
    wanted = (target_attr or "").strip().lower()
    out: list[RuleBox] = []
    for box in parsed:
        if box.stage != stage:
            continue
        attr = (box.attribute or "").strip()
        if not attr:
            out.append(_with_attr(box, target_attr))
        elif attr.lower() == wanted:
            out.append(box)
    return out


def apply_one(
    result: ChannelResult,
    opts: PipelineOptions,
    auth_file: Path,
    cancel_event: threading.Event | None = None,
) -> None:
    """
    Retrieve rulebox details for one ChannelResult in place.

    Never raises: failures are logged and leave the channel report intact.
    """
    if result.error is not None or not result.rows:
        return
    if _is_cancelled(cancel_event):
        return

    stages = tuple(
        s
        for s in (opts.rulebox_stages or ())
        if s in (STAGE_EXPORT, STAGE_INTERMEDIATE)
    )
    if not stages:
        return

    try:
        sel = result.selection
        html_text = (
            _read_html(result.html_path) if STAGE_EXPORT in stages else ""
        )
        attrs_filter = tuple(opts.rulebox_attrs or ())
        targets = collect_targets(
            result.rows,
            html_text,
            stages,
            attrs_filter,
            match=opts.rulebox_attr_match,
        )
        if not targets:
            print(
                f"[INFO] rulebox: no matching attributes for {sel.channel_name}"
            )
            return

        cache_dir = opts.rulebox_cache_dir
        export_path = export_cache_path(cache_dir, sel.channel_id)
        inter_path = intermediate_cache_path(cache_dir, sel.site_id)

        export_cache = (
            {} if opts.refresh or not cache_is_current(export_path)
            else load_cache(export_path)
        )
        inter_cache = (
            {} if opts.refresh or not cache_is_current(inter_path)
            else load_cache(inter_path)
        )

        export_targets = [t for t in targets if t.stage == STAGE_EXPORT]
        inter_targets = [t for t in targets if t.stage == STAGE_INTERMEDIATE]

        failures: list[tuple[focus.FocusTarget, str]] = []
        export_dirty = False
        inter_dirty = False
        inter_updates: dict[str, list[RuleBox]] = {}

        # Phase 1: export focus pages. They also expose the upstream
        # intermediate column's applied boxes, which we cache into the site
        # intermediate cache so other exports do not re-fetch them.
        missing_export = [t for t in export_targets if t.attr not in export_cache]
        if missing_export:
            pages = focus.fetch_pages(
                missing_export,
                sel.site_id,
                sel.channel_id,
                auth_file,
                cancel_event=cancel_event,
            )
            for page in pages:
                target = page.target
                if page.error:
                    if page.error != "cancelled":
                        failures.append((target, page.error))
                    continue
                parsed = parse_focus_page(
                    page.html or "",
                    fallback_stage=target.stage,
                    fallback_attr=target.attr,
                )
                export_boxes = _boxes_for_target(
                    parsed, STAGE_EXPORT, target.attr
                )
                if not export_boxes:
                    # Never cache an empty parse as "no ruleboxes": that
                    # hides page-structure changes until --refresh. Leave
                    # the attribute uncached so a future run can retry.
                    hint = (
                        ""
                        if _has_rulebox_list(page.html or "")
                        else " (no dataflow-ul-* list in page)"
                    )
                    print(
                        f"[WARN] rulebox export/{target.attr}: no boxes "
                        f"parsed{hint}; not cached"
                    )
                    failures.append(
                        (target, "no ruleboxes parsed (not cached)")
                    )
                    continue
                export_cache[target.attr] = export_boxes
                export_dirty = True

                # One export page can expose intermediate box groups for
                # more than one attribute; cache each group separately.
                bonus_by_attr: dict[str, list[RuleBox]] = {}
                for box in parsed:
                    if box.stage == STAGE_EXPORT or not box.attribute:
                        continue
                    bonus_by_attr.setdefault(box.attribute, []).append(box)
                for bonus_attr, bonus_boxes in bonus_by_attr.items():
                    inter_cache[bonus_attr] = bonus_boxes
                    inter_updates[bonus_attr] = bonus_boxes
                    inter_dirty = True

        # Phase 2: intermediate focus pages still missing after phase 1.
        missing_inter = [t for t in inter_targets if t.attr not in inter_cache]
        if missing_inter and not _is_cancelled(cancel_event):
            pages = focus.fetch_pages(
                missing_inter,
                sel.site_id,
                sel.channel_id,
                auth_file,
                cancel_event=cancel_event,
            )
            for page in pages:
                target = page.target
                if page.error:
                    if page.error != "cancelled":
                        failures.append((target, page.error))
                    continue
                parsed = parse_focus_page(
                    page.html or "",
                    fallback_stage=target.stage,
                    fallback_attr=target.attr,
                )
                inter_boxes = _boxes_for_target(
                    parsed, STAGE_INTERMEDIATE, target.attr
                )
                if not inter_boxes:
                    hint = (
                        ""
                        if _has_rulebox_list(page.html or "")
                        else " (no dataflow-ul-* list in page)"
                    )
                    print(
                        f"[WARN] rulebox intermediate/{target.attr}: no "
                        f"boxes parsed{hint}; not cached"
                    )
                    failures.append(
                        (target, "no ruleboxes parsed (not cached)")
                    )
                    continue
                inter_cache[target.attr] = inter_boxes
                inter_updates[target.attr] = inter_boxes
                inter_dirty = True

        if export_dirty:
            save_cache(export_path, export_cache)
        if inter_dirty:
            update_cache(inter_path, inter_updates)

        collected: list[RuleBox] = []
        for target in export_targets:
            if target.attr in export_cache:
                collected.extend(export_cache[target.attr])
        for target in inter_targets:
            if target.attr in inter_cache:
                collected.extend(inter_cache[target.attr])

        row_pos = row_position_map(result.rows)
        stage_rank = {STAGE_INTERMEDIATE: 0, STAGE_EXPORT: 1}
        fallback_row = len(result.rows or []) + 1
        collected.sort(
            key=lambda b: (
                row_pos.get(
                    (b.stage, (b.attribute or "").lower()), fallback_row
                ),
                stage_rank.get(b.stage, 9),
                b.order,
                (b.attribute or "").lower(),
            )
        )
        if collected:
            result.ruleboxes = collected

        for target, error in failures:
            print(f"[WARN] rulebox {target.stage}/{target.attr}: {error}")
        box_count = len(collected)
        note = f", {len(failures)} page(s) failed" if failures else ""
        print(
            f"[INFO] rulebox: {box_count} box(es) for {sel.channel_name}{note}"
        )
    except Exception as exc:  # noqa: BLE001
        print(
            f"[WARN] rulebox enrichment skipped for "
            f"{result.selection.channel_name}: {type(exc).__name__}: {exc}"
        )
