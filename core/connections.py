"""
Connection classification for the first sheet.

The dataflow overview page lists each column's upstream connections as an
ordered field-id list on the column's own ``<li>`` (``connection="..."``).
The first token is the main connection; every later token is a sub
connection. Connections into a field are resolved to attribute names so the
report can label each ``Import -> Intermediate`` / ``Intermediate -> Export``
edge as ``Main`` / ``Sub`` / ``Warning Connection`` regardless of how the
row list was produced (including manually pasted HTML).

This module is pure parsing: it never performs network requests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import unescape

from attInvestigator import ExportParser, ImportParser, IntermediateParser

PLACEHOLDER = "[Column not defined]"

STAGE_INTERMEDIATE = "intermediate"
STAGE_EXPORT = "export"

STATUS_MAIN = "Main"
STATUS_SUB = "Sub"
# Source attribute disappeared from the data source: the overview still
# draws the connection line, but in red (typically [Column not defined]).
STATUS_WARNING = "Warning Connection"
# The overview lists connection(s) into this column, but the rulebox detail
# (focus) page contains no ruleboxes, i.e. it shows no connection.
STATUS_ERROR = "Error Connection"
# Synthetic row added by core.twig for a Text Template reference.
STATUS_TWIG = "Twig Reference"
# No upstream attribute for this edge.
STATUS_NONE = "—"


def _decode(text: str) -> str:
    """Decode entity-encoded attribute names the same way rows are cleaned."""
    if "&" not in text:
        return text
    for _ in range(3):
        decoded = unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def _is_placeholder(name: str | None) -> bool:
    return bool(name) and name.strip().casefold() == PLACEHOLDER.casefold()


def _link_status(index: int, resolved_name: str | None) -> str:
    if resolved_name is None or _is_placeholder(resolved_name):
        return STATUS_WARNING
    return STATUS_MAIN if index == 0 else STATUS_SUB


@dataclass
class ConnectionMap:
    """Resolved upstream links for one parsed page.

    ``import_links`` maps (import attr, intermediate attr) to Main/Sub/
    Warning; ``export_links`` maps (intermediate attr, export attr) the
    same way. Unconnected columns have no entries.
    """

    import_links: dict[tuple[str, str], str] = field(default_factory=dict)
    export_links: dict[tuple[str, str], str] = field(default_factory=dict)

    def import_status(self, import_attr: str, inter_attr: str) -> str | None:
        return self.import_links.get(
            ((import_attr or "").strip(), (inter_attr or "").strip())
        )

    def export_status(self, inter_attr: str, export_attr: str) -> str | None:
        return self.export_links.get(
            ((inter_attr or "").strip(), (export_attr or "").strip())
        )


def from_sections(
    import_section: str,
    inter_section: str,
    export_section: str = "",
    has_export: bool = False,
) -> ConnectionMap:
    """Build a ConnectionMap from already-split slimedit sections."""
    source_links = ImportParser().read_links(import_section)
    inter_links = IntermediateParser().read_links(inter_section)
    export_links = (
        ExportParser().read_links(export_section) if has_export else []
    )

    source_names: dict[str, str] = {}
    for name, field_id, _downstream in source_links:
        if field_id and field_id not in source_names:
            source_names[field_id] = _decode(name).strip()

    inter_names: dict[str, str] = {}
    for name, field_id, _upstream in inter_links:
        if field_id and field_id not in inter_names:
            inter_names[field_id] = _decode(name).strip()

    import_map: dict[tuple[str, str], str] = {}
    # 1) The target's own ordered connection list: first token is Main,
    #    later tokens are Sub.
    for name, _field_id, tokens in inter_links:
        inter_name = _decode(name).strip()
        for index, token in enumerate(tokens):
            source_name = source_names.get(token)
            status = _link_status(index, source_name)
            key = (
                (source_name if source_name is not None else token).strip(),
                inter_name,
            )
            import_map.setdefault(key, status)

    # 2) The frontend draws every source-output -> intermediate-input edge
    #    from the source's ``connection-output`` list. Some edges (e.g. a
    #    source referenced by a rulebox) appear only there and are not in
    #    the intermediate's own connection list; they are non-main (Sub),
    #    except a missing/placeholder source, which stays Warning.
    for name, _field_id, downstream in source_links:
        source_name = _decode(name).strip()
        warning = _is_placeholder(source_name)
        for token in downstream:
            inter_name = inter_names.get(token)
            if inter_name is None:
                continue
            key = (source_name, inter_name)
            if key in import_map:
                continue
            import_map[key] = STATUS_WARNING if warning else STATUS_SUB

    export_map: dict[tuple[str, str], str] = {}
    for name, _field_id, tokens in export_links:
        export_name = _decode(name).strip()
        for index, token in enumerate(tokens):
            inter_name = inter_names.get(token)
            status = _link_status(index, inter_name)
            key = (
                (inter_name if inter_name is not None else token).strip(),
                export_name,
            )
            export_map.setdefault(key, status)

    return ConnectionMap(import_links=import_map, export_links=export_map)
