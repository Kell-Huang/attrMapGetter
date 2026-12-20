from __future__ import annotations

import argparse
import sys
from pathlib import Path

from core.version import APP_NAME, APP_VERSION


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    from core.settings import resolve_path, section

    parser = argparse.ArgumentParser(
        prog="attrMapGetter",
        description=(
            "Batch fetch and parse Productsup dataflow attributes. "
            "Prompts for project / site / channel selections, downloads "
            "the slimedit HTML for each channel, parses it, and writes "
            "one Excel report (one sheet per project)."
        ),
    )
    parser.add_argument(
        "--ui",
        choices=("gui", "cli"),
        default="gui",
        help="User interface to use (default: gui).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=resolve_path(section("paths")["out_dir"]),
        metavar="DIR",
        help="Output directory for the HTML cache and report " "(default: ./output).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Refresh all caches (overview HTML, Twig and rulebox) and "
            "re-fetch from Productsup."
        ),
    )
    parser.add_argument(
        "--no-site-folders",
        action="store_true",
        help=(
            "Write per-channel reports directly under reports/{project}/ "
            "instead of reports/{project}/{site}/."
        ),
    )
    parser.add_argument(
        "--active-only",
        action="store_true",
        help=(
            "Only include active channels: the GUI hides inactive channels "
            "and skips them at run time; the CLI lists/selects active "
            "channels only."
        ),
    )
    parser.add_argument(
        "--rulebox",
        action="store_true",
        help=(
            "Fetch applied rulebox details for export-stage attributes and "
            "add a Ruleboxes sheet to each channel report."
        ),
    )
    parser.add_argument(
        "--rulebox-intermediate",
        action="store_true",
        help=(
            "Also fetch intermediate-stage ruleboxes (implies --rulebox; "
            "may significantly increase processing time)."
        ),
    )
    parser.add_argument(
        "--rulebox-attrs",
        default="",
        metavar="ATTRS",
        help=(
            "Comma-separated attribute names/keywords to limit rulebox "
            "retrieval (default: all attributes that have ruleboxes)."
        ),
    )
    parser.add_argument(
        "--rulebox-attr-match",
        choices=("exact", "broad"),
        default=None,
        help=(
            "How --rulebox-attrs are matched: 'exact' compares full names "
            "case-insensitively (default), 'broad' matches any substring."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {APP_VERSION}",
    )
    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    # Import core.models early, deferring heavier modules (openpyxl,
    # requests, PySide6) until they are actually needed.
    from core.models import PipelineOptions
    from core.settings import section

    parser = _build_parser()
    args = parser.parse_args(argv)

    stages: list[str] = []
    if args.rulebox or args.rulebox_intermediate:
        stages.append("export")
    if args.rulebox_intermediate:
        stages.append("intermediate")
    rulebox_attrs = tuple(
        part.strip() for part in (args.rulebox_attrs or "").split(",") if part.strip()
    )
    if rulebox_attrs and not stages:
        print(
            "[ERROR] --rulebox-attrs requires --rulebox "
            "(or --rulebox-intermediate).",
            file=sys.stderr,
        )
        return 1
    if args.rulebox_attr_match and not rulebox_attrs:
        print(
            "[ERROR] --rulebox-attr-match requires --rulebox-attrs.",
            file=sys.stderr,
        )
        return 1
    if args.rulebox_intermediate:
        print(
            "[WARN] Fetching intermediate-stage ruleboxes may significantly "
            "increase processing time.",
            file=sys.stderr,
        )

    group_by_site = (
        False
        if args.no_site_folders
        else bool(section("report").get("group_by_site", True))
    )
    opts = PipelineOptions(
        out_dir=args.out,
        refresh=args.refresh,
        rulebox_stages=tuple(stages),
        rulebox_attrs=rulebox_attrs,
        rulebox_attr_match=args.rulebox_attr_match or "exact",
        group_by_site=group_by_site,
        active_only=args.active_only,
    )

    if args.ui == "gui":
        try:
            from ui import gui
        except ImportError as exc:
            _report_gui_import_error(exc)
            return 1
        return int(gui.run(opts))

    from ui import cli

    return int(cli.run(opts))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _report_gui_import_error(exc: ImportError) -> None:
    """
    Print a message that distinguishes 'PySide6 missing' from
    'some other import inside ui/gui failed'.

    PySide6 raises ImportError with exc.name set to 'PySide6' or one of
    its submodules (e.g. 'PySide6.QtWidgets'). Any other ImportError is
    surfaced verbatim so real bugs are not hidden behind a misleading
    'install PySide6' hint.
    """
    name = exc.name or ""
    message = str(exc)

    is_pyside = name.startswith("PySide6") or "PySide6" in message
    if is_pyside:
        print(
            "[ERROR] PySide6 is required for the GUI. "
            "Install it with 'pip install PySide6', "
            "or run with '--ui cli'.",
            file=sys.stderr,
        )
    else:
        print(
            f"[ERROR] Failed to load the GUI: {message}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    sys.exit(main())
