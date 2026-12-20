# Changelog

All notable changes to attrMapGetter are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and versions use the `vX.Y.Z` form shown by `python main.py --version` and
the GUI header.

## [v0.2.0] - 2026-12-20

### Added

- Report **Connection columns** in the first sheet of every channel report:
  `Import Connection` / `Export Connection` with `Main`, `Sub`,
  `Warning Connection`, `Error Connection`, `Twig Reference` and `—`
  labels, backed by the new `core.connections.ConnectionMap`. Connection
  lists are read from each column's explicit `connection` attribute (with
  a fallback to the `connection-input` / `connection-output` divs).
- Optional **site subfolders** for reports: `reports/{project}/{site}/`
  by default, flat `reports/{project}/` when `report.group_by_site` is
  `false`, the GUI checkbox **Split reports into site subfolders** is
  unchecked, or the CLI flag `--no-site-folders` is passed. Duplicate
  site names and Windows case-only collisions are resolved with
  `__{site_id}` / `__{channel_id}` suffixes.
- Parallel per-channel report writing via `report.write_workers`
  (process pool capped at 6 workers, serial fallback if the pool cannot
  start), plus shared prebuilt style arrays for all workbooks and a
  streaming write-only `Ruleboxes_summary` workbook.
- Rulebox retrieval improvements: per-site intermediate deduplication,
  24-hour negative cache for empty intermediate pages, lower-cased cache
  and pending keys, cache checkpointing every 15 s, streaming focus
  fetches with a rolling requests-per-minute cap, and feed/request
  progress callbacks.
- Redesigned login dialog with a dark brand rail, step ticks and a
  warm-paper content pane; Enter submits the active step from any field
  or the verification-method picker, invalid fields are highlighted,
  and OTP codes accept spaces.
- Main window restyled to share the login dialog's theme (full-width ink
  header band with orange spine, warm cards, card eyebrows and icon
  tiles, terminal-style log, burnt-orange primary actions). Self-painted
  widgets (`_MainHeaderBand`, `_LoginBrandPanel`, `_StepTicks`) take
  their palette and numeral font from `style.qss` `qproperty-*` rules.
- GUI package split into focused modules: `ui/theme.py` (metadata, icons,
  message boxes, QSS loader), `ui/widgets.py` (factories and painted
  panels), `ui/login.py` (`LoginWorker`, `LoginDialog`) and
  `ui/main_window.py` (`AttrMapGetterWindow`, `_ApiWorker`);
  `ui/gui.py` is now a thin entry point that keeps the legacy `ui.gui`
  import surface working.
- `core/version.py` as the single source of truth for the application
  name and version (shared by `main.py` and the GUI).
- GitHub Actions workflow `.github/workflows/tests.yml` running the
  offline unittest suite on Ubuntu and Windows with Python 3.13.

### Changed

- First-sheet rule cells now use **Detailed Rulebox** text (title plus
  `Label: value` parameter lines) when rulebox details were retrieved;
  columns with several boxes number them `1.Title` and paused boxes show
  `(🚫Paused)`. The `Ruleboxes` sheet and the cross-channel summary keep
  separate `Rulebox Title`, `Detailed Rulebox`, `Order` and `Status`
  columns.
- `main.py --version` and the GUI header pill read `core.version`;
  version bumped from `v0.1.0` to `v0.2.0`.
- Login dialog and main window share one QSS theme (`style.qss`);
  `QSplitter` and self-painted widget styles are no longer set inline.
- README architecture, directory tree, configuration and test sections
  updated for the new modules, report layout and CI workflow.

### Fixed

- `report.group_by_site: false` is honoured when neither the GUI checkbox
  nor `--no-site-folders` overrides it (previously the CLI default forced
  `true`).
- Site folder and channel filename de-duplication is case-insensitive,
  preventing overwrites on Windows.
- Explicit `<li connection>` parsing: empty `connection=""` attributes no
  longer grab a downstream div's links, and results no longer depend on
  DOM order.
- Login validation errors highlight the correct field (including
  `username` errors on the email field) and generic errors clear stale
  invalid markers.
- Twig/rulebox cache lookups ignore attribute casing differences between
  feeds and between report titles and focus-page titles.

## [v0.1.0] - 2026-11-24

- Initial baseline: project/site/channel selection, overview HTML
  fetch/cache, attribute parsing, Twig reference rows, rulebox detail
  retrieval and caches, per-channel Excel reports, Ruleboxes summary,
  GUI and CLI entry points, Keycloak login flow and DPAPI saved password.
