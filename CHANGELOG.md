# Changelog

All notable changes to attrMapGetter are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and versions use the `vX.Y.Z` form shown by `python main.py --version` and
the GUI header.

## [v0.3.0] - 2026-12-20

### Added

- Parallel HTML parsing: with three or more pages the parse stage runs in
  a spawn process pool (`http.pipeline.parse_workers`, default `0` =
  automatic, capped at 6 workers); fewer pages or a pool failure fall back
  to serial parsing with the same per-channel results and error strings.
- Report-writing progress and cancellation: `reporter.write_reports`
  accepts `on_progress(done, total, selection, status)` and
  `cancel_event`; feeds are submitted one worker slot at a time, feeds
  not started when cancelled are marked `ERROR: cancelled` and skipped
  (not failures, excluded from `_errors.xlsx`), and the GUI shows
  `Writing n/N` while reports are written.
- Batched Twig enrichment across channels (`twig.apply_many`): all
  missing focus pages from every channel are planned against shared
  per-site / per-channel caches first, then fetched in one heterogeneous
  `focus.fetch_requests` batch (intermediate targets deduplicated per
  site) before rows are augmented.
- Cancelled runs are distinguished from failures: `ChannelResult.cancelled`,
  GUI/CLI summaries and result dialogs report cancelled channels
  separately.
- Excel cell-limit handling: text that would exceed Excel's 32,767-character
  cell limit (normally `Detailed Rulebox`) is clipped with an English
  first-line warning (`⚠ TRUNCATED: Excel cell limit is 32,767 chars;
  original … omitted …`), highlighted in the warning colours (`FFF2CC`
  fill, `7F6000` text) and keeps the `… [truncated N chars]` marker at the
  end. Main-sheet cells combining several ruleboxes list every title in
  the warning line, and the omitted text is not stored in the workbook.
- Report-writer warnings (cell-limit truncation, shared list truncation
  and streaming fallback notes) are collected through `on_warning` and
  forwarded to the GUI log panel through the new `PipelineWorker.warning`
  signal (the CLI prints them as `[WARN]` lines).

### Changed

- Long rulebox list parameters are stored inside workbooks instead of
  per-feed `*_rulebox_lists/*.txt` sidecar files. A `Rulebox Lists` sheet
  holds one row per value with `List Ref`, `Param`, `Stage`, `Attribute`,
  `Order`, `Rulebox`, `Box ID`, `PID`, `Index` and `Value` columns; a
  list used by several ruleboxes gets one block of rows per usage.
  Intermediate-stage lists are shared per site in
  `Rulebox Lists__{timestamp}.xlsx` (site folder when `group_by_site` is
  on, otherwise project folder as `{site}__Rulebox Lists__...`),
  deduplicated across the site's feeds; each feed workbook's sheet keeps
  only its own export-stage lists and is skipped when there are none.
- Compact list blocks in the main sheet, `Ruleboxes` sheet and
  `Ruleboxes_summary` now include a `List Ref: L-…` line and a
  `Full list:` location line so each list can be found: intermediate
  lists name the shared site workbook file and sheet (`Full list:
  Rulebox Lists__{timestamp}.xlsx, sheet "Rulebox Lists"`), export lists
  name only the sheet (`Full list: sheet "Rulebox Lists"`) in the feed's
  own workbook. The shared site workbooks are planned before channel
  reports are written so the previews can reference the actual file
  name; sites whose feeds were all cancelled get no workbook.
- `Rulebox Lists` sheets (shared per-site and per-feed export sheets)
  are written by streaming row XML directly into the workbook zip while
  keeping openpyxl's header row, styles, column widths, frozen panes,
  autofilter and final sheet dimension; an openpyxl cell-writer fallback
  runs if streaming fails. Values, data types and styles match the old
  writer, while a 308,963-row sheet drops from ~49 s to ~3 s.
- List compaction thresholds and preview size now live in
  `config/settings.json` under `report.rulebox_lists`: `min_values`
  raised from `10` to `100`, `min_chars` from `500` to `5000` (`0`
  disables the length check), plus configurable `param_names`,
  `preview_values`, `preview_max_chars` and `sheet_name`.
- The old `full list:` sidecar path line is no longer written in the
  main sheet, the `Ruleboxes` sheet or `Ruleboxes_summary` (replaced by
  the `Full list:` location line above); the summary keeps the compact
  preview only and does not store full lists.
- CLI cancellation summary: cancelled channels are reported separately
  (`Done: S succeeded, C cancelled, F failed.`), and the exit code is `0`
  only when nothing failed or was cancelled.

### Fixed

- The Cancel button now works while channels for unloaded tree nodes are
  being fetched: the API fetch stops between calls, the pipeline does not
  start, and the window returns to a ready state.
- Cancelled channels are no longer counted as failures or included in
  `_errors.xlsx`, the summary, the auth-failure prompt or the "Reports
  ready" dialog.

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
