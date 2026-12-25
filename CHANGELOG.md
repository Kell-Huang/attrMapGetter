# Changelog

All notable changes to attrMapGetter are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and versions use the `vX.Y.Z` form shown by `python main.py --version` and
the GUI header.

## [v0.5.0] - 2026-12-25

### Added

- Rulebox database-backed selects (`<select class="list-from-db"
  set="...">`, e.g. **Negative Blacklist** / **Blacklist Entire Word**)
  now render the list **name** instead of the raw id in rulebox details
  (per-channel reports, summary and Site Rule Mapping). Names come from
  the dataflow `POST /action/get-columns` response, which returns every
  list of the site at once; the mapping is cached per site at
  `output/cache/rulebox/lists/site_{site_id}.json` and never expires.
  One request per site (single-flight per-site lock; `--refresh` forces a
  refetch; clearing the Rulebox cache deletes it too; a missing id is
  refreshed once during a live run). Requests reuse the `pu_auth.json`
  session, the focus page's CSRF token and its rotated session-cookie
  snapshot; any failure logs one warning and falls back to the raw id.
  Rulebox caches keep raw ids (only the displayed copy is rewritten), so
  renames are picked up after refresh. Existing rulebox caches lack the
  `db_list` marker and keep showing ids until refreshed/cleared once.
- **Site Rule Mapping Only** GUI option (Options card, off by default,
  remembered in `config/ui_state.ini` as `options/site_rule_mapping_only`,
  no CLI flag): writes one site-level workbook
  `reports/{project}/{site}/{site_name}_ruleboxes_{timestamp}.xlsx`
  instead of per-channel reports, `Ruleboxes`, `Ruleboxes_summary` and
  shared list workbooks (`_errors.xlsx` is still written). The first
  sheet (`{site_name}`) has 7 columns — `feed name`, `link`
  (`Selection.feed_url` from `Channel.url`), `Export attribute`, `rules`,
  `Intermediate attribute`, `rules`, `Import attribute` — with one row
  per retained main-connection chain (Export ← Main/Warning Intermediate
  ← Main/Warning Import); rows without Export or Main/Warning
  Intermediate are dropped, missing imports show `NOT MAPPED`, missing
  rules show `/`, and `[Column not defined]` placeholder names are kept.
  `rulebox_attrs` + Exact/Broad filter retained chains (Export or
  Intermediate match) and produce the red no-rule row suffix
  `{channel_name} - no related {first 10 attrs} rule(s)` (channel name
  only when no attrs filter). Retained chains fetch both Export and
  Intermediate ruleboxes even when the intermediate-stage toggle is off;
  with "Fetch rulebox details" off all rules are `/`. Long lists are
  stored once per site in a wide `Rulebox Lists` sheet (one
  `List Ref L-...` column per unique ref, `Full list:` naming the sheet
  and column; overflow continues as `Rulebox Lists (2)` etc.). The
  original per-channel report path is unchanged.

### Changed

- Session expiry handling now relies only on real server responses.
  Saved `pu_auth.json` cookie `expires` values are client-side metadata
  (the dataflow session can keep working well past the advertised 30
  minutes), so the Start precheck dialog, GUI/CLI expiry warnings,
  expiry tooltip countdown and `login.session_warn_minutes` setting were
  removed. `core/session.py` expiry helpers remain diagnostic only.
  Authentication failures are detected from actual 401/403/unauthorized
  responses and focus/overview login-redirect warnings, which trigger
  the **Session may have expired / Login again now?** prompt after a run
  (focus warnings are now tracked too).

### Fixed

- Selected rows in the left channel tree no longer show the platform
  style's blue highlight strip in the branch gutter (left of the
  checkbox). `QTreeView::branch:hover` / `:selected` now use the same
  cream/peach backgrounds as the rows so the selection highlight is
  continuous.
- GUI login no longer depends on a real channel/overview page and no
  longer fails with `Unrecognized login page` when the Keycloak login
  succeeded but the configured landing page is inaccessible. Login
  starts and verifies on the dataflow root (`endpoints.login_default_url`
  is now `https://dataflow.productsup.com/`); the highlighted/checked/
  active channel selection was removed. After authentication, any
  non-auth ProductsUp landing page (HTTP < 500, no Keycloak login form)
  with a Dataflow session cookie (`PHPSESSID`) saves the session —
  Keycloak cookies alone are not accepted and overview page markers are
  no longer checked during login. If that landing page returns HTTP
  401/403/404 the cookies are still saved with a warning (`Signed in, but
  landing page returned HTTP <code> (no access to <url>)`); without a
  login cookie the failure reads `Signed in, but no access to <url> (HTTP
  <code>)`, with only Keycloak cookies `Signed in, but no dataflow
  session cookie was set (...)`, and otherwise `Not authenticated yet:
  no session cookie after loading <url>`. Wrong passwords, incomplete
  OTP and password-reset steps remain unchanged.

## [v0.4.0] - 2026-12-20

### Changed

- GUI refresh checkbox is now labelled **Refresh all caches (HTML + Twig
  + rulebox)** with a tooltip listing what is bypassed; the CLI
  `--refresh` help says the same.
- Channel tree search is debounced (200 ms) and its placeholder/tooltip
  state that only nodes already loaded in the tree are searched.
- Cache manager dialog sizes its minimum width from the button row
  (with extra horizontal slack on **Clear selected ...**) so button
  labels never clip under wider font metrics; the Options card **Reload
  config** / **Caches ...** buttons also get a little horizontal slack.
- Result dialogs list failed channels (up to 10, with a `… (+N more; see
  _errors.xlsx)` hint) and the **Retry failed** button re-runs only those
  channels with the options of the finished run.
- Settings derived at import time are now re-derived on reload: modules
  register `core.settings.on_reload` hooks (`models`, `api`, `fetcher`,
  `focus`, `http_retry`, `login`, `parser`, `reporter`), `PipelineOptions`
  defaults read `section()` through `default_factory`, and auth-file /
  host helpers resolve settings per call. `reload_settings()` is now
  atomic: it validates the new file first and restores the previous
  settings if a derived value is invalid; `settings_diff()` reports
  changed dotted keys.

### Added

- **ACTIVE ONLY** toggle in the Channels card (control row under the
  search field, next to Expand/Collapse): hides inactive channels in the
  tree and excludes them from the run (checked inactive rows keep their
  checkmarks but are skipped; turning the toggle off restores them). It
  combines with the tree search, applies to channels loaded after it is
  switched on, updates the footer hint with the hidden count, and logs
  how many checked inactive channels were skipped when a run starts. The
  choice is remembered in `config/ui_state.ini` (`options/active_only`);
  CLI: `--active-only` filters inactive channels out of the interactive
  channel list and turns the GUI toggle on at launch.
- Result dialogs (reports ready / all channels failed) gained an **Open
  reports folder** button that opens the reports directory in the OS file
  manager; a warning is shown if the folder is missing or cannot be
  opened. `ui.theme` gained `_show_message_with_actions`,
  `_information_with_actions` and `_warning_with_actions` helpers
  (returning the clicked action key).
- The GUI remembers its last options (output folder, refresh, split by
  site, rulebox switches/attrs/match mode, window geometry and splitter)
  in `config/ui_state.ini` (`paths.ui_state_file`, git-ignored); restored
  on start, saved on close, and explicit CLI flags still override the
  remembered values for that launch.
- Session expiry precheck: `core/session.py` reads the earliest
  `pu_auth.json` cookie expiry for the Dataflow host
  (`session_expiry`, `session_remaining_minutes`, `format_remaining`).
  The GUI logs the remaining time, shows it in the Login tooltip and asks
  before starting when the cookie is expired or within
  `login.session_warn_minutes` (default 10, matching the roughly
  30-minute server cookie lifetime) with options to log in now,
  continue, or cancel. The CLI prints the same notice after the base
  URLs.
- **Reload config** button in the Options card: re-reads
  `config/settings.json` (or the `ATTRMAPGETTER_CONFIG` file) without
  restarting. On success it lists the changed dotted keys and notes,
  updates the Output dir / Split-by-site defaults when the user has not
  customised them, rebuilds the API client and re-checks the session when
  `hosts`/`paths` changed, re-applies `style.qss`, and refreshes the
  session-expiry notice; on failure the previous settings stay active and
  a warning explains why. Blocked while a pipeline or login is running.
- Cache manager (`core/cache.py`, `ui/cache_dialog.py`): **Caches ...**
  button in the Options card opens a dialog listing the Overview HTML,
  Twig and Rulebox cache categories under the current output folder with
  file counts, sizes and a total. It can refresh the stats, open the
  output folder, and clear the selected categories after a confirmation
  (reports are never touched; partial deletion errors are reported; the
  rulebox in-process empty-result cache is reset). Clearing is disabled
  while a pipeline or channel fetch is running.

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
