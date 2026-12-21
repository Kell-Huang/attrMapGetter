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
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import focus, rulebox_lists
from .focus import STAGE_EXPORT, STAGE_INTERMEDIATE
from .models import ChannelResult, PipelineOptions

PLACEHOLDER = "[Column not defined]"


def _attr_cache_key(attr: str) -> str:
    """Case-insensitive key for intermediate cache, pending and empty caches."""
    return str(attr or "").strip().lower()

# Bump when RuleBox gains fields that existing cached JSON does not carry;
# old cache files are treated as missing and re-fetched automatically.
# v3: description extraction now preserves literal escaped angle brackets
#     (e.g. "< br />") and is scoped to the card's title-bar.
CACHE_VERSION = 3
CACHE_VERSION_KEY = "__version__"

# Empty intermediate focus pages (no rulebox containers) are remembered for a
# while so later feeds / runs do not retry the same page. Entries are kept in
# memory and persisted next to the site cache as site_{site}.empty.json.
NEGATIVE_CACHE_TTL_SECONDS = 86400.0
_NEGATIVE_CACHE_VERSION = 1
# Applied rulebox metadata ---------------------------------------------------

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


class _Selectors:
    """Frontend DOM contracts used by the focus-page parser.

    Keep ids, class names and data/input attribute names in this single
    place so frontend markup changes only require updating one table.
    """

    ID_INPUT = "dataflow-ul-input"
    ID_OUTPUT = "dataflow-ul-output"
    STAGE_LISTS = (
        (ID_INPUT, STAGE_INTERMEDIATE),
        (ID_OUTPUT, STAGE_EXPORT),
    )
    RULEBOX_LIST_IDS = frozenset({ID_INPUT, ID_OUTPUT})

    CLASS_COLUMN_TITLE = "dataflow-column-title"
    CLASS_BOX = "box"
    CLASS_TITLE_BAR = "title-bar"
    CLASS_TITLE = "title"
    CLASS_FORM = "form"
    CLASS_LIST_FROM_DB = "list-from-db"
    CLASS_SEGMENTS_CONTAINER = "segments-container"
    CLASS_SEGMENT = "segment"
    CLASS_SCHEDULING_CONTAINER = "box-scheduling-container"
    CLASS_SCHEDULING = "box-scheduling"
    CLASS_SCHEDULING_DATES = "box-scheduling-dates"
    CLASS_HELP_TEXT = "help-text"

    ATTR_BOX = "box"
    ATTR_PID = "data-pid"
    ATTR_TITLE = "data-title"
    ATTR_TAGS = "tags"
    ATTR_GROUPS = "groups"
    ATTR_I18N_KEY = "data-i18n-key"
    ATTR_SEGMENT_ID = "data-segment-id"
    ATTR_ORIGINAL_TITLE = "data-original-title"
    ATTR_WEEKDAY = "data-weekday"

    NAME_SCHEDULE_RANGE_START = "box-scheduling-range-start"
    NAME_SCHEDULE_RANGE_END = "box-scheduling-range-end"
    SCHEDULE_ALWAYS = "always_execute"
    SCHEDULE_DATES = "define_dates"
    SCHEDULE_RANGE = "define_range"
    ACTIVE_WEEKDAY_CLASSES = ("active", "btn-primary", "selected")

    PAUSED_TOKENS = frozenset(
        {"paused", "disabled", "box-paused", "box-disabled"}
    )


# Text-level regexes only. DOM structure is handled by _TreeBuilder; the
# single raw-attribute regex is used to keep the pre-unescape tooltip text.
_TEXTAREA_RE = re.compile(
    r'(<textarea\b(?:[^>"\']|"[^"]*"|\'[^\']*\')*>)(.*?)(</textarea\s*>)',
    re.DOTALL | re.IGNORECASE,
)
_ATTR_RE = re.compile(
    r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*([\'"])(.*?)\2', re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")
_TEMPLATE_TAG_RE = re.compile(
    r"<template\b[^>]*>|</template\s*>", re.IGNORECASE
)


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
    # Database-backed select source ("blacklist" for list-from-db). Value
    # keeps the raw list id so cache stays rename-safe; report display
    # resolves the name via core.rulebox_lists.
    db_list: str = ""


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
                    **({"db_list": p.db_list} if p.db_list else {}),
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
                    db_list=str(raw.get("db_list") or ""),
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


def _parse_raw_attrs(text: str) -> dict[str, str]:
    """Attribute values exactly as written (still entity-escaped)."""
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(text):
        key = m.group(1).lower()
        if key not in out:
            out[key] = m.group(3)
    return out


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text", "raw_attrs")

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
        # Populated only for elements carrying the tooltip attribute so the
        # parser can preserve escaped angle brackets from the raw markup.
        self.raw_attrs: dict[str, str] | None = None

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
    """Build a DOM containing only rulebox lists and column-title rows.

    Focus pages carry a lot of surrounding chrome and rulebox library
    markup that the parser never reads. Retaining only the target ``<ul>``
    subtrees and column-title ``<li>`` rows (in document order) gives
    ``parse_focus_page`` / ``diagnose_focus_page`` the same view while
    avoiding node objects for the rest of the page.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.stack: list[_Node] = []

    @staticmethod
    def _is_capture_root(
        tag: str, attrs: list[tuple[str, str | None]]
    ) -> bool:
        if tag == "ul":
            for key, value in attrs:
                if (
                    key == "id"
                    and value in _Selectors.RULEBOX_LIST_IDS
                ):
                    return True
        elif tag == "li":
            for key, value in attrs:
                if (
                    key == "class"
                    and _Selectors.CLASS_COLUMN_TITLE
                    in (value or "").split()
                ):
                    return True
        return False

    def _make_node(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> _Node:
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        parent = self.stack[-1] if self.stack else self.root
        node = _Node(tag, a, parent)
        if _Selectors.ATTR_ORIGINAL_TITLE in a:
            node.raw_attrs = _parse_raw_attrs(self.get_starttag_text() or "")
        parent.children.append(node)
        return node

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.stack and not self._is_capture_root(tag, attrs):
            return
        node = self._make_node(tag, attrs)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if not self.stack and not self._is_capture_root(tag, attrs):
            return
        self._make_node(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS or not self.stack:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if not self.stack:
            return
        parent = self.stack[-1]
        parent.children.append(_Node("#text", parent=parent, text=data))


def _escape_textareas(html_text: str) -> str:
    """Make raw textarea contents safe for HTMLParser while keeping value."""

    def repl(match: re.Match[str]) -> str:
        inner = html_lib.unescape(match.group(2))
        return match.group(1) + html_lib.escape(inner, quote=False) + match.group(3)

    return _TEXTAREA_RE.sub(repl, html_text)


def _strip_template_blocks(html_text: str) -> str:
    """Drop <template> definition blocks (never applied rulebox cards).

    Focus pages embed every unapplied rulebox template at the end of the
    document; skipping them avoids parsing hundreds of KB that the sidebar
    parser never uses. Nested templates are handled by depth counting.
    """
    out: list[str] = []
    last = 0
    depth = 0
    block_start = 0
    for match in _TEMPLATE_TAG_RE.finditer(html_text):
        token = match.group(0)
        if token.startswith("</"):
            if depth == 0:
                continue
            depth -= 1
            if depth == 0:
                out.append(html_text[last:block_start])
                last = match.end()
        else:
            if depth == 0:
                block_start = match.start()
            depth += 1
    if depth > 0:
        out.append(html_text[last:block_start])
        last = len(html_text)
    out.append(html_text[last:])
    return "".join(out)


def _parse_document(html_text: str) -> _Node:
    text = html_text or ""
    # Fast path for error/empty pages: the parser below only keeps these
    # marker elements, so a page without any of them yields an empty tree.
    if not text or not any(
        marker in text
        for marker in (
            _Selectors.ID_INPUT,
            _Selectors.ID_OUTPUT,
            _Selectors.CLASS_COLUMN_TITLE,
        )
    ):
        return _Node("#root")
    builder = _TreeBuilder()
    # Escape textarea bodies first so markup-looking template text inside a
    # rulebox textarea is not mistaken for a <template> definition block.
    cleaned = _strip_template_blocks(
        _escape_textareas(text)
    )
    builder.feed(cleaned)
    builder.close()
    return builder.root


# ---------------------------------------------------------------------------
# Focus page structure
# ---------------------------------------------------------------------------


def _top_level_lis(ul: _Node) -> list[_Node]:
    """Direct rulebox card <li> nodes inside a list container (DOM order)."""
    out: list[_Node] = []

    def walk(node: _Node, inside_li: bool) -> None:
        for child in node.children:
            if child.tag == "#text":
                continue
            if child.tag == "li":
                if not inside_li:
                    out.append(child)
                walk(child, True)
            else:
                walk(child, inside_li)

    walk(ul, False)
    return out


def _diagnostic_hint_from_root(root: _Node) -> str:
    issues = _diagnose_root(root)
    return f" ({'; '.join(issues)})" if issues else ""


def _is_box_node(li: _Node) -> bool:
    return _Selectors.CLASS_BOX in li.classes() and bool(
        (li.attrs.get(_Selectors.ATTR_BOX) or "").strip()
    )


def _text_excluding(node: _Node, skip: _Node | None) -> str:
    parts: list[str] = []

    def walk(current: _Node) -> None:
        if current is skip:
            return
        if current.tag == "#text":
            parts.append(current.text)
            return
        for child in current.children:
            walk(child)

    walk(node)
    return _norm_text(" ".join(parts))


def _column_title_info(node: _Node) -> dict[str, str]:
    label = next((n for n in node.iter() if n.tag == "label"), None)
    key = ""
    if label is not None:
        key = (label.attrs.get(_Selectors.ATTR_I18N_KEY) or "").strip()
    return {"key": key, "name": _text_excluding(node, label)}


def diagnose_focus_page(html_text: str) -> list[str]:
    """Describe structural reasons a focus page yields no usable ruleboxes."""
    return _diagnose_root(_parse_document(html_text))


def _diagnose_root(root: _Node) -> list[str]:
    nodes = list(root.iter())
    issues: list[str] = []
    wanted_ids = {_Selectors.ID_INPUT, _Selectors.ID_OUTPUT}
    lists = [
        n
        for n in nodes
        if n.tag == "ul" and (n.attrs.get("id") or "") in wanted_ids
    ]
    if not lists:
        issues.append(
            f"no rulebox list containers (#{_Selectors.ID_INPUT} / "
            f"#{_Selectors.ID_OUTPUT})"
        )
    elif not any(
        _is_box_node(li) for ul in lists for li in _top_level_lis(ul)
    ):
        issues.append("rulebox list present but no .box cards found")
    if not any(
        n.tag == "li" and _Selectors.CLASS_COLUMN_TITLE in n.classes()
        for n in nodes
    ):
        issues.append(
            f"no column titles (.{_Selectors.CLASS_COLUMN_TITLE})"
        )
    return issues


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
            if n.tag != "#text"
            and _Selectors.CLASS_SEGMENTS_CONTAINER in n.classes()
        ),
        None,
    )
    if container is None:
        return ()
    out: list[str] = []
    for n in container.iter():
        if n.tag == "#text" or _Selectors.CLASS_SEGMENT not in n.classes():
            continue
        sid = (n.attrs.get(_Selectors.ATTR_SEGMENT_ID) or "").strip()
        label = _norm_text(n.text_content()) or (
            n.attrs.get(_Selectors.ATTR_I18N_KEY) or ""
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
            if n.tag != "#text"
            and _Selectors.CLASS_SCHEDULING_CONTAINER in n.classes()
        ),
        None,
    )
    scope = container if container is not None else li
    checked = ""
    for n in scope.iter():
        if (
            n.tag == "input"
            and _Selectors.CLASS_SCHEDULING in n.classes()
            and "checked" in n.attrs
        ):
            checked = (n.attrs.get("value") or "").strip()
            break
    if not checked or checked == _Selectors.SCHEDULE_ALWAYS:
        return "Always execute"

    timezone = _first_text(scope, "i") if container is not None else ""
    if checked == _Selectors.SCHEDULE_DATES:
        parts: list[str] = []
        if timezone:
            parts.append(f"timezone: {timezone}")
        dates_node = next(
            (
                n
                for n in scope.iter()
                if n.tag != "#text"
                and _Selectors.CLASS_SCHEDULING_DATES in n.classes()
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

    if checked == _Selectors.SCHEDULE_RANGE:
        parts = []
        if timezone:
            parts.append(f"timezone: {timezone}")
        start = _input_value(scope, _Selectors.NAME_SCHEDULE_RANGE_START)
        end = _input_value(scope, _Selectors.NAME_SCHEDULE_RANGE_END)
        if start:
            parts.append(f"start: {start}")
        if end:
            parts.append(f"end: {end}")
        weekdays: list[str] = []
        for n in scope.iter():
            if n.tag != "button" or _Selectors.ATTR_WEEKDAY not in n.attrs:
                continue
            cls = n.classes()
            if any(c in cls for c in _Selectors.ACTIVE_WEEKDAY_CLASSES):
                label = _norm_text(n.text_content()) or n.attrs.get(
                    _Selectors.ATTR_WEEKDAY, ""
                )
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
            if n.tag == "div" and _Selectors.CLASS_FORM in n.classes()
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
        db_list = ""
        if node.tag == "select":
            kind = "select"
            if _Selectors.CLASS_LIST_FROM_DB in node.classes():
                db_list = "blacklist"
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
                db_list=db_list,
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
        if n.tag == "#text" or _Selectors.CLASS_TITLE not in n.classes():
            continue
        for child in n.iter():
            if child.tag == "#text":
                continue
            key = (child.attrs.get(_Selectors.ATTR_I18N_KEY) or "").strip()
            if key:
                return _norm_text(html_lib.unescape(key))
    return ""


def _description(li: _Node) -> str:
    """
    Description shown under the title (tooltip text on the title-bar).

    Reads the raw attribute captured from the start tag first so escaped
    literal angle brackets are not confused with real HTML tags. Falls back
    to the parsed title-bar DOM and finally the help-text i18n key.
    """
    title_bar = next(
        (
            n
            for n in li.iter()
            if n.tag != "#text"
            and _Selectors.CLASS_TITLE_BAR in n.classes()
        ),
        None,
    )
    if title_bar is not None:
        for n in title_bar.iter():
            if n.tag == "#text":
                continue
            raw = None
            if n.raw_attrs is not None:
                raw = n.raw_attrs.get(_Selectors.ATTR_ORIGINAL_TITLE)
            candidates = [raw] if raw is not None else []
            parsed = n.attrs.get(_Selectors.ATTR_ORIGINAL_TITLE)
            if parsed and parsed not in candidates:
                candidates.append(parsed)
            for candidate in candidates:
                if not candidate:
                    continue
                cleaned = _clean_tooltip(candidate)
                if cleaned:
                    return cleaned

    for n in li.iter():
        if (
            n.tag != "#text"
            and _Selectors.CLASS_HELP_TEXT in n.classes()
        ):
            key = (n.attrs.get(_Selectors.ATTR_I18N_KEY) or "").strip()
            if key:
                return _clean_tooltip(key)
    return ""


def _parse_box(
    li: _Node, stage: str, attribute: str, order: int
) -> RuleBox | None:
    attrs = li.attrs
    box_id = (
        attrs.get(_Selectors.ATTR_BOX) or ""
    ).strip()
    if not box_id:
        return None
    classes = li.classes()
    paused = any(
        token in _Selectors.PAUSED_TOKENS for token in classes
    )
    return RuleBox(
        stage=stage,
        attribute=attribute,
        order=order,
        box_id=box_id,
        pid=(attrs.get(_Selectors.ATTR_PID) or "").strip(),
        title=(attrs.get(_Selectors.ATTR_TITLE) or "").strip(),
        paused=paused,
        segments=_parse_segments(li),
        schedule=_parse_schedule(li),
        tags=_split_csv(attrs.get(_Selectors.ATTR_TAGS, "")),
        groups=_split_csv(attrs.get(_Selectors.ATTR_GROUPS, "")),
        params=_parse_params(li),
        display_title=_display_title(li),
        description=_description(li),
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
    return _parse_boxes_from_root(
        _parse_document(html_text),
        fallback_stage=fallback_stage,
        fallback_attr=fallback_attr,
    )


def parse_focus_page_with_hint(
    html_text: str,
    *,
    fallback_stage: str | None = None,
    fallback_attr: str | None = None,
) -> tuple[list[RuleBox], str]:
    """Parse once and also return the diagnostic hint used on empty results."""
    root = _parse_document(html_text)
    boxes = _parse_boxes_from_root(
        root,
        fallback_stage=fallback_stage,
        fallback_attr=fallback_attr,
    )
    return boxes, _diagnostic_hint_from_root(root)


def _parse_boxes_from_root(
    root: _Node,
    *,
    fallback_stage: str | None = None,
    fallback_attr: str | None = None,
) -> list[RuleBox]:
    nodes = list(root.iter())
    titles: list[tuple[int, dict[str, str]]] = []
    lists: dict[str, list[tuple[int, _Node]]] = {}
    for index, node in enumerate(nodes):
        if node.tag == "ul":
            ul_id = node.attrs.get("id") or ""
            if ul_id in _Selectors.RULEBOX_LIST_IDS:
                lists.setdefault(ul_id, []).append((index, node))
        elif (
            node.tag == "li"
            and _Selectors.CLASS_COLUMN_TITLE in node.classes()
        ):
            titles.append((index, _column_title_info(node)))

    boxes: list[RuleBox] = []
    for ul_id, default_stage in _Selectors.STAGE_LISTS:
        # A page may repeat the list id when it carries several columns; map
        # each list independently to the column title that follows it.
        for list_index, node in lists.get(ul_id, ()):
            next_title = next(
                (title for index, title in titles if index > list_index), None
            )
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
            for li in _top_level_lis(node):
                if not _is_box_node(li):
                    continue
                order += 1
                box = _parse_box(li, stage, attribute, order)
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
        tmp = _tmp_path(path)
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
        print(f"[WARN] cannot write rulebox cache {path}: {exc}")


def _tmp_path(path: Path) -> Path:
    """Unique temporary sibling so concurrent writers never share a .tmp."""
    return path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )


def _path_key(path: Path) -> str:
    """Stable lock/cache key for a path.

    Deliberately avoids ``Path.resolve()``: on Windows a path under an 8.3
    short name (e.g. ``RUNNER~1``) resolves differently before and after
    its parent directory exists, so one cache file could get two locks.
    """
    return os.path.normcase(os.path.abspath(os.fspath(path)))


_cache_locks_guard = threading.Lock()
_cache_locks: dict[str, threading.Lock] = {}


def _cache_lock(path: Path) -> threading.Lock:
    key = _path_key(path)
    with _cache_locks_guard:
        lock = _cache_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _cache_locks[key] = lock
        return lock


def update_cache(
    path: Path,
    updates: dict[str, list[RuleBox]],
    *,
    normalize_keys: bool = False,
) -> None:
    """
    Merge updates into a shared cache file under a per-file lock.

    Used for the per-site intermediate cache, which several channels in the
    same run may write to concurrently. With ``normalize_keys`` attribute
    names are lower-cased so old mixed-case files stop duplicating entries.
    """
    if normalize_keys:
        updates = {
            _attr_cache_key(attr): boxes
            for attr, boxes in updates.items()
            if _attr_cache_key(attr)
        }
    if not updates:
        return
    with _cache_lock(path):
        merged = load_cache(path) if cache_is_current(path) else {}
        if normalize_keys:
            normalized: dict[str, list[RuleBox]] = {}
            for attr, boxes in merged.items():
                key = _attr_cache_key(attr)
                if key:
                    normalized[key] = boxes
            merged = normalized
        merged.update(updates)
        save_cache(path, merged)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

# (done_feeds, total_feeds, done_requests, total_requests, message)
ProgressFn = Callable[[int, int, int, int, str], None]

_negative_lock = threading.Lock()
_negative_inter: dict[tuple[str, str], tuple[float, str]] = {}
# Serializes enrichment runs so two concurrent callers cannot fetch the same
# intermediate attribute at the same time; the short-term negative cache is
# consulted once the lock is held.
_apply_lock = threading.Lock()


def _negative_path_key(path: Path) -> str:
    return _path_key(path)


def _negative_sidecar(path: Path) -> Path:
    return path.with_name(f"{path.stem}.empty.json")


def _negative_read_disk(sidecar: Path) -> dict[str, dict[str, object]]:
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if (
        not isinstance(raw, dict)
        or raw.get("__version__") != _NEGATIVE_CACHE_VERSION
    ):
        return {}
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return {}
    out: dict[str, dict[str, object]] = {}
    for name, item in entries.items():
        if not isinstance(item, dict):
            continue
        key = _attr_cache_key(str(name))
        if not key:
            continue
        previous = out.get(key)
        if previous is not None:
            prev_ts = previous.get("ts")
            cur_ts = item.get("ts")
            if isinstance(prev_ts, (int, float)) and (
                not isinstance(cur_ts, (int, float)) or prev_ts > cur_ts
            ):
                continue
        out[key] = item
    return out


def _negative_write_disk(
    sidecar: Path, entries: dict[str, dict[str, object]]
) -> None:
    payload = {
        "__version__": _NEGATIVE_CACHE_VERSION,
        "entries": entries,
    }
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_path(sidecar)
        try:
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            tmp.replace(sidecar)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    except OSError as exc:
        print(f"[WARN] cannot write rulebox empty cache {sidecar}: {exc}")


def _negative_drop_disk(sidecar: Path, attr: str) -> None:
    key = _attr_cache_key(attr)
    entries = _negative_read_disk(sidecar)
    if key not in entries:
        return
    entries.pop(key, None)
    if entries:
        _negative_write_disk(sidecar, entries)
        return
    try:
        sidecar.unlink()
    except OSError:
        pass


def _negative_get(path: Path, attr: str) -> str | None:
    normalized = _attr_cache_key(attr)
    if not normalized:
        return None
    key = (_negative_path_key(path), normalized)
    now_mono = time.monotonic()
    with _negative_lock:
        entry = _negative_inter.get(key)
        if entry is not None:
            recorded_at, hint = entry
            if now_mono - recorded_at <= NEGATIVE_CACHE_TTL_SECONDS:
                return hint
            _negative_inter.pop(key, None)

        # Fall back to the sidecar written by an earlier run.
        sidecar = _negative_sidecar(path)
        entries = _negative_read_disk(sidecar)
        item = entries.get(normalized)
        if item is None:
            return None
        ts = item.get("ts")
        if not isinstance(ts, (int, float)):
            return None
        age = time.time() - float(ts)
        if age < 0 or age > NEGATIVE_CACHE_TTL_SECONDS:
            _negative_drop_disk(sidecar, normalized)
            return None
        raw_hint = item.get("hint")
        hint = raw_hint if isinstance(raw_hint, str) else ""
        _negative_inter[key] = (now_mono - age, hint)
        return hint


def _negative_set(path: Path, attr: str, hint: str) -> None:
    normalized = _attr_cache_key(attr)
    if not normalized:
        return
    key = (_negative_path_key(path), normalized)
    now_mono = time.monotonic()
    now_wall = time.time()
    with _negative_lock:
        _negative_inter[key] = (now_mono, hint or "")
        sidecar = _negative_sidecar(path)
        entries = _negative_read_disk(sidecar)
        for name in list(entries):
            item = entries[name]
            ts = item.get("ts")
            if (
                not isinstance(ts, (int, float))
                or now_wall - float(ts) > NEGATIVE_CACHE_TTL_SECONDS
                or now_wall < float(ts)
            ):
                entries.pop(name, None)
        entries[normalized] = {"ts": now_wall, "hint": hint or ""}
        _negative_write_disk(sidecar, entries)


def _negative_clear(path: Path, attr: str) -> None:
    normalized = _attr_cache_key(attr)
    if not normalized:
        return
    key = (_negative_path_key(path), normalized)
    with _negative_lock:
        _negative_inter.pop(key, None)
        _negative_drop_disk(_negative_sidecar(path), normalized)


def reset_negative_cache() -> None:
    """Clear the in-memory empty-page cache (persisted entries remain)."""
    with _negative_lock:
        _negative_inter.clear()


class _ProgressReporter:
    """Thread-safe progress snapshot forwarded to the optional callback."""

    def __init__(
        self, callback: ProgressFn | None, total_feeds: int
    ) -> None:
        self._callback = callback
        self._lock = threading.Lock()
        self.total_feeds = total_feeds
        self.done_feeds = 0
        self.done_requests = 0
        self.total_requests = 0

    def set(
        self,
        *,
        done_feeds: int | None = None,
        done_requests: int | None = None,
        total_requests: int | None = None,
    ) -> None:
        with self._lock:
            if done_feeds is not None:
                self.done_feeds = done_feeds
            if done_requests is not None:
                self.done_requests = done_requests
            if total_requests is not None:
                self.total_requests = total_requests

    def advance_feed(self) -> None:
        with self._lock:
            self.done_feeds += 1

    def emit(self, message: str = "") -> None:
        callback = self._callback
        if callback is None:
            return
        with self._lock:
            args = (
                self.done_feeds,
                self.total_feeds,
                self.done_requests,
                self.total_requests,
            )
        try:
            callback(*args, message)
        except Exception:  # noqa: BLE001
            pass

    def say(self, text: str) -> None:
        """Print a log line and mirror it to the progress callback."""
        print(text)
        self.emit(text)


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


def _iter_fetched_pages(
    requests: list[tuple[focus.FocusRequest, object]],
    auth_file: Path,
    cancel_event: threading.Event | None,
    reporter: _ProgressReporter,
    *,
    base_done: int,
):
    """Yield (request, meta, page) as pages complete, updating progress."""
    if not requests:
        return
    state = {"done": 0}

    def on_progress(done: int, _total: int) -> None:
        state["done"] = done
        reporter.set(done_requests=base_done + done)
        reporter.emit()

    focus_requests = [request for request, _ in requests]
    pages = focus.iter_requests(
        focus_requests,
        auth_file,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )
    completed = False
    try:
        for index, _request, page in pages:
            request, meta = requests[index]
            yield request, meta, page
        completed = True
    finally:
        close = getattr(pages, "close", None)
        if close is not None:
            close()
        # Account for custom/test fetchers that never invoke on_progress.
        if completed and state["done"] < len(requests):
            reporter.set(done_requests=base_done + len(requests))
            reporter.emit()


def _prefetch_list_names(
    parsed: list[RuleBox],
    *,
    request: focus.FocusRequest,
    page: focus.FocusPage,
    cache_dir: Path,
    auth_file: Path,
    refresh: bool,
    attempted_sites: set[str],
    cancel_event: threading.Event | None,
) -> None:
    """Fetch the site list-name map right when a DB-list page is parsed.

    Using the page's own CSRF token and session-cookie snapshot avoids
    staleness from later requests (the focus response rotates PHPSESSID).
    """
    db_params = [
        p for box in parsed for p in box.params if p.db_list and p.value.strip()
    ]
    if not db_params:
        return
    site_id = str(request.site_id)
    if site_id in attempted_sites:
        return
    path = rulebox_lists.lists_cache_path(cache_dir, site_id)
    mapping = rulebox_lists.get_cached_lists(path)
    needed = {p.value.strip() for p in db_params}
    if (
        mapping is not None
        and not refresh
        and all(item in mapping for item in needed)
    ):
        return
    token = rulebox_lists.extract_csrf_token(page.html or "")
    if not token:
        return
    try:
        referer = focus.focus_url(
            request.site_id,
            request.channel_id,
            request.target.stage,
            request.target.url_id,
        )
    except ValueError:
        return
    attempted_sites.add(site_id)
    rulebox_lists.ensure_lists(
        path,
        site_id,
        channel_id=str(request.channel_id),
        token=token,
        referer_url=referer,
        auth_file=auth_file,
        refresh=refresh,
        needed_ids=needed,
        cookies=tuple(page.cookies),
        cancel_event=cancel_event,
    )


def _resolve_list_names(
    boxes: list[RuleBox],
    *,
    site_id: str,
    cache_dir: Path,
) -> list[RuleBox]:
    """Replace db-list ids with cached names on a display copy of boxes.

    Cached rulebox boxes keep their raw list ids; only the copies attached
    to results are rewritten so renames can be picked up on later runs.
    """
    db_params = [
        p for box in boxes for p in box.params if p.db_list and p.value.strip()
    ]
    if not db_params:
        return boxes
    path = rulebox_lists.lists_cache_path(cache_dir, site_id)
    mapping = rulebox_lists.get_cached_lists(path)
    if not mapping:
        return boxes

    out: list[RuleBox] = []
    for box in boxes:
        changed = False
        params: list[RuleBoxParam] = []
        for param in box.params:
            raw_id = param.value.strip()
            info = mapping.get(raw_id) if param.db_list and raw_id else None
            name = (
                str(info.get("name") or "").strip()
                if isinstance(info, dict)
                else ""
            )
            if name and name != param.value:
                params.append(replace(param, value=name))
                changed = True
            else:
                params.append(param)
        out.append(
            replace(box, params=tuple(params)) if changed else box
        )
    return out


def _apply_many_locked(
    results: list[ChannelResult],
    opts: PipelineOptions,
    auth_file: Path,
    cancel_event: threading.Event | None,
    progress: ProgressFn | None,
) -> None:
    active = [
        result
        for result in results
        if result.error is None and result.rows
    ]
    if not active or _is_cancelled(cancel_event):
        return

    requested_stages = tuple(
        s
        for s in (opts.rulebox_stages or ())
        if s in (STAGE_EXPORT, STAGE_INTERMEDIATE)
    )
    if not requested_stages:
        return
    # In the Site Rule Mapping Only report both sides of every retained
    # main chain (Export and Intermediate) are needed regardless of the
    # intermediate-stage toggle; targets are narrowed to retained chains.
    site_mapping_only = bool(
        getattr(opts, "site_rule_mapping_only", False)
    )
    stages = (
        (STAGE_EXPORT, STAGE_INTERMEDIATE)
        if site_mapping_only
        else requested_stages
    )
    site_mapping_mod = None
    if site_mapping_only:
        from . import site_mapping as site_mapping_mod

    cache_dir = opts.rulebox_cache_dir
    attrs_filter = tuple(opts.rulebox_attrs or ())
    site_inter_paths: dict[str, Path] = {}
    site_inter_caches: dict[str, dict[str, list[RuleBox]]] = {}
    site_inter_updates: dict[str, dict[str, list[RuleBox]]] = {}
    site_inter_dirty: set[str] = set()
    list_fetch_attempted: set[str] = set()
    entries: list[dict[str, object]] = []

    # -- plan: collect targets and load caches --------------------------
    for res in active:
        if _is_cancelled(cancel_event):
            break
        sel = res.selection
        html_text = (
            _read_html(res.html_path) if STAGE_EXPORT in stages else ""
        )
        if site_mapping_only:
            chains = site_mapping_mod.build_chains(
                res, attrs_filter, opts.rulebox_attr_match
            )
            allowed: set[tuple[str, str]] = set()
            for chain in chains:
                export_name = chain.export_attr.strip()
                if export_name:
                    allowed.add(
                        (STAGE_EXPORT, _attr_cache_key(export_name))
                    )
                inter_name = chain.intermediate_attr.strip()
                if inter_name:
                    allowed.add(
                        (STAGE_INTERMEDIATE, _attr_cache_key(inter_name))
                    )
            if allowed:
                raw_targets = collect_targets(
                    res.rows,
                    html_text,
                    stages,
                    None,
                    match=opts.rulebox_attr_match,
                )
                targets = [
                    target
                    for target in raw_targets
                    if (target.stage, _attr_cache_key(target.attr))
                    in allowed
                ]
            else:
                targets = []
        else:
            targets = collect_targets(
                res.rows,
                html_text,
                stages,
                attrs_filter,
                match=opts.rulebox_attr_match,
            )
        site_id = sel.site_id
        if site_id not in site_inter_paths:
            inter_path = intermediate_cache_path(cache_dir, site_id)
            site_inter_paths[site_id] = inter_path
            loaded_inter: dict[str, list[RuleBox]] = {}
            if not opts.refresh and cache_is_current(inter_path):
                for name, boxes in load_cache(inter_path).items():
                    key = _attr_cache_key(name)
                    if key:
                        loaded_inter[key] = boxes
            site_inter_caches[site_id] = loaded_inter
            site_inter_updates[site_id] = {}

        export_path = export_cache_path(cache_dir, sel.channel_id)
        export_cache = (
            {}
            if opts.refresh or not cache_is_current(export_path)
            else load_cache(export_path)
        )
        entries.append(
            {
                "result": res,
                "site_id": site_id,
                "targets": targets,
                "export_targets": [
                    t for t in targets if t.stage == STAGE_EXPORT
                ],
                "inter_targets": [
                    t for t in targets if t.stage == STAGE_INTERMEDIATE
                ],
                "export_path": export_path,
                "export_cache": export_cache,
                "export_dirty": False,
                "failures": [],
                # Export attributes whose focus page parsed to zero ruleboxes.
                "empty_targets": set(),
            }
        )

    if not entries:
        return

    reporter = _ProgressReporter(progress, len(entries))

    # -- export requests: one per (channel, export attribute) -----------
    export_requests: list[tuple[focus.FocusRequest, dict[str, object]]] = []
    for entry in entries:
        sel = entry["result"].selection  # type: ignore[union-attr]
        for target in entry["export_targets"]:  # type: ignore[union-attr]
            if target.attr in entry["export_cache"]:  # type: ignore[operator]
                continue
            export_requests.append(
                (
                    focus.FocusRequest(
                        target, entry["site_id"], sel.channel_id  # type: ignore[arg-type]
                    ),
                    entry,
                )
            )

    reporter.set(total_requests=len(export_requests))
    reporter.say(
        f"[INFO] rulebox: {len(entries)} feed(s), "
        f"{len(export_requests)} export page(s) to fetch"
    )

    for entry in entries:
        if entry["targets"]:
            continue
        reporter.advance_feed()
        reporter.say(
            f"[INFO] rulebox: no matching attributes for "
            f"{entry['result'].selection.channel_name}"  # type: ignore[union-attr]
        )

    flush_interval = 15.0
    last_export_flush = time.monotonic()

    def flush_export_caches() -> None:
        nonlocal last_export_flush
        for item in entries:
            if item["export_dirty"]:
                save_cache(item["export_path"], item["export_cache"])  # type: ignore[arg-type]
                item["export_dirty"] = False
        last_export_flush = time.monotonic()

    if export_requests and not _is_cancelled(cancel_event):
        for request, entry, page in _iter_fetched_pages(
            export_requests,
            auth_file,
            cancel_event,
            reporter,
            base_done=0,
        ):
            if _is_cancelled(cancel_event):
                break
            # Checkpoint finished feeds regularly so an interrupted batch
            # keeps its progress instead of losing every fetched page.
            if time.monotonic() - last_export_flush >= flush_interval:
                flush_export_caches()
            target = request.target
            if page.error:
                if page.error != "cancelled":
                    entry["failures"].append((target, page.error))  # type: ignore[union-attr]
                    reporter.say(
                        f"[WARN] rulebox export/{target.attr}: {page.error}"
                    )
                continue
            parsed, hint = parse_focus_page_with_hint(
                page.html or "",
                fallback_stage=target.stage,
                fallback_attr=target.attr,
            )
            _prefetch_list_names(
                parsed,
                request=request,
                page=page,
                cache_dir=cache_dir,
                auth_file=auth_file,
                refresh=bool(opts.refresh),
                attempted_sites=list_fetch_attempted,
                cancel_event=cancel_event,
            )
            export_boxes = _boxes_for_target(
                parsed, STAGE_EXPORT, target.attr
            )
            if not export_boxes:
                # Never cache an empty parse as "no ruleboxes": that
                # hides page-structure changes until --refresh.
                entry["failures"].append(  # type: ignore[union-attr]
                    (target, "no ruleboxes parsed (not cached)")
                )
                entry["empty_targets"].add(target.attr.lower())  # type: ignore[union-attr]
                reporter.say(
                    f"[WARN] rulebox export/{target.attr}: no boxes "
                    f"parsed{hint}; not cached"
                )
                continue
            entry["export_cache"][target.attr] = export_boxes  # type: ignore[index]
            entry["export_dirty"] = True

            # One export page can expose intermediate box groups for
            # more than one attribute; cache each group separately.
            bonus_by_attr: dict[str, list[RuleBox]] = {}
            for box in parsed:
                if box.stage == STAGE_EXPORT or not box.attribute:
                    continue
                bonus_key = _attr_cache_key(box.attribute)
                if not bonus_key:
                    continue
                bonus_by_attr.setdefault(bonus_key, []).append(box)
            if bonus_by_attr:
                site_id = entry["site_id"]
                inter_cache = site_inter_caches[site_id]  # type: ignore[index]
                updates = site_inter_updates[site_id]  # type: ignore[index]
                inter_path = site_inter_paths[site_id]  # type: ignore[index]
                for bonus_key, bonus_boxes in bonus_by_attr.items():
                    inter_cache[bonus_key] = bonus_boxes
                    updates[bonus_key] = bonus_boxes
                    site_inter_dirty.add(site_id)  # type: ignore[arg-type]
                    _negative_clear(inter_path, bonus_key)

    # Persist export caches even if a later phase is cancelled.
    flush_export_caches()

    export_done = len(export_requests)

    # -- intermediate requests: deduplicated per (site, attribute) ------
    pending: dict[tuple[str, str], dict[str, object]] = {}
    for entry in entries:
        site_id = entry["site_id"]
        inter_cache = site_inter_caches[site_id]  # type: ignore[index]
        for target in entry["inter_targets"]:  # type: ignore[union-attr]
            cache_key = _attr_cache_key(target.attr)
            if not cache_key or cache_key in inter_cache:
                continue
            key = (site_id, cache_key)  # type: ignore[assignment]
            rec = pending.get(key)
            if rec is None:
                rec = {
                    "site_id": site_id,
                    "attr": target.attr,
                    "cache_key": cache_key,
                    "channel_id": entry["result"].selection.channel_id,  # type: ignore[union-attr]
                    "error": None,
                    # Confirmed empty parse (current or negative cache).
                    "empty": False,
                }
                pending[key] = rec

    inter_requests: list[
        tuple[focus.FocusRequest, dict[str, object]]
    ] = []
    skipped_negative = 0
    for rec in pending.values():
        inter_path = site_inter_paths[rec["site_id"]]  # type: ignore[index]
        attr = rec["attr"]  # type: ignore[assignment]
        if not opts.refresh:
            hint = _negative_get(inter_path, attr)  # type: ignore[arg-type]
            if hint is not None:
                rec["error"] = (
                    "no ruleboxes parsed (skipped recent empty result)"
                )
                rec["empty"] = True
                skipped_negative += 1
                continue
        request = focus.FocusRequest(
            focus.FocusTarget(STAGE_INTERMEDIATE, attr, attr),  # type: ignore[arg-type]
            rec["site_id"],  # type: ignore[arg-type]
            rec["channel_id"],  # type: ignore[arg-type]
        )
        inter_requests.append((request, rec))

    reporter.set(
        done_requests=export_done,
        total_requests=export_done + len(inter_requests),
    )
    if skipped_negative:
        reporter.say(
            f"[INFO] rulebox: skipped {skipped_negative} intermediate "
            f"page(s) with recent empty result"
        )
    if inter_requests:
        reporter.say(
            f"[INFO] rulebox: {len(inter_requests)} intermediate page(s) "
            f"to fetch"
        )
    else:
        reporter.emit()

    last_inter_flush = time.monotonic()

    def flush_inter_caches() -> None:
        nonlocal last_inter_flush
        for site_id in list(site_inter_dirty):
            updates = site_inter_updates[site_id]
            if updates:
                update_cache(
                    site_inter_paths[site_id], updates, normalize_keys=True
                )
                updates.clear()
        site_inter_dirty.clear()
        last_inter_flush = time.monotonic()

    if inter_requests and not _is_cancelled(cancel_event):
        for request, rec, page in _iter_fetched_pages(
            inter_requests,
            auth_file,
            cancel_event,
            reporter,
            base_done=export_done,
        ):
            if _is_cancelled(cancel_event):
                break
            if time.monotonic() - last_inter_flush >= flush_interval:
                flush_inter_caches()
            target = request.target
            attr = rec["attr"]  # type: ignore[assignment]
            if page.error:
                if page.error != "cancelled":
                    rec["error"] = page.error
                    reporter.say(
                        f"[WARN] rulebox intermediate/{attr}: {page.error}"
                    )
                continue
            parsed, hint = parse_focus_page_with_hint(
                page.html or "",
                fallback_stage=target.stage,
                fallback_attr=target.attr,
            )
            _prefetch_list_names(
                parsed,
                request=request,
                page=page,
                cache_dir=cache_dir,
                auth_file=auth_file,
                refresh=bool(opts.refresh),
                attempted_sites=list_fetch_attempted,
                cancel_event=cancel_event,
            )
            inter_boxes = _boxes_for_target(
                parsed, STAGE_INTERMEDIATE, target.attr
            )
            if not inter_boxes:
                site_id = rec["site_id"]
                rec["error"] = "no ruleboxes parsed (not cached)"
                rec["empty"] = True
                _negative_set(
                    site_inter_paths[site_id],  # type: ignore[index]
                    attr,  # type: ignore[arg-type]
                    hint,
                )
                reporter.say(
                    f"[WARN] rulebox intermediate/{attr}: no boxes "
                    f"parsed{hint}; not cached"
                )
                continue
            site_id = rec["site_id"]
            _negative_clear(
                site_inter_paths[site_id],  # type: ignore[index]
                attr,  # type: ignore[arg-type]
            )
            cache_key = rec.get("cache_key") or _attr_cache_key(attr)
            site_inter_caches[site_id][cache_key] = inter_boxes  # type: ignore[index]
            site_inter_updates[site_id][cache_key] = inter_boxes  # type: ignore[index]
            site_inter_dirty.add(site_id)  # type: ignore[arg-type]

    flush_inter_caches()

    # -- attach boxes + per-feed summaries ------------------------------
    stage_rank = {STAGE_INTERMEDIATE: 0, STAGE_EXPORT: 1}
    for entry in entries:
        if not entry["targets"]:
            continue
        res = entry["result"]
        export_cache = entry["export_cache"]
        collected: list[RuleBox] = []
        for target in entry["export_targets"]:  # type: ignore[union-attr]
            if target.attr in export_cache:  # type: ignore[operator]
                collected.extend(export_cache[target.attr])  # type: ignore[index]
        site_id = entry["site_id"]
        inter_cache = site_inter_caches[site_id]  # type: ignore[index]
        for target in entry["inter_targets"]:  # type: ignore[union-attr]
            cache_key = _attr_cache_key(target.attr)
            if cache_key in inter_cache:
                collected.extend(inter_cache[cache_key])

        row_pos = row_position_map(res.rows)
        fallback_row = len(res.rows or []) + 1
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
            collected = _resolve_list_names(
                collected,
                site_id=str(site_id),
                cache_dir=cache_dir,
            )
            res.ruleboxes = collected

        empty_attrs = getattr(res, "empty_ruleboxes", None)
        if empty_attrs is None:
            empty_attrs = set()
            try:
                res.empty_ruleboxes = empty_attrs
            except Exception:  # noqa: BLE001
                pass
        for name in entry["empty_targets"]:  # type: ignore[union-attr]
            empty_attrs.add((STAGE_EXPORT, str(name).lower()))

        failed_pages = len(entry["failures"])  # type: ignore[arg-type]
        for target in entry["inter_targets"]:  # type: ignore[union-attr]
            cache_key = _attr_cache_key(target.attr)
            if cache_key in inter_cache:
                continue
            rec = pending.get((site_id, cache_key))
            if rec is not None and rec.get("error"):
                failed_pages += 1
            if rec is not None and rec.get("empty"):
                empty_attrs.add((STAGE_INTERMEDIATE, target.attr.lower()))

        reporter.advance_feed()
        note = (
            f", {failed_pages} page(s) failed" if failed_pages else ""
        )
        reporter.say(
            f"[INFO] rulebox: {len(collected)} box(es) for "
            f"{res.selection.channel_name}{note}"
        )


def apply_many(
    results: list[ChannelResult],
    opts: PipelineOptions,
    auth_file: Path,
    cancel_event: threading.Event | None = None,
    progress: ProgressFn | None = None,
) -> None:
    """
    Retrieve rulebox details for several channels in one batched run.

    Export focus pages are fetched per channel (their cache is per channel);
    intermediate focus pages are deduplicated per site across all channels.
    Empty intermediate parses are remembered in memory for a short time so
    they are not re-requested by later feeds. Never raises: failures are
    logged and leave channel reports intact.
    """
    try:
        with _apply_lock:
            _apply_many_locked(
                list(results), opts, auth_file, cancel_event, progress
            )
    except Exception as exc:  # noqa: BLE001
        print(
            f"[WARN] rulebox enrichment skipped: "
            f"{type(exc).__name__}: {exc}"
        )


def apply_one(
    result: ChannelResult,
    opts: PipelineOptions,
    auth_file: Path,
    cancel_event: threading.Event | None = None,
) -> None:
    """Single-channel convenience wrapper around :func:`apply_many`."""
    try:
        with _apply_lock:
            _apply_many_locked([result], opts, auth_file, cancel_event, None)
    except Exception as exc:  # noqa: BLE001
        print(
            f"[WARN] rulebox enrichment skipped for "
            f"{result.selection.channel_name}: {type(exc).__name__}: {exc}"
        )
