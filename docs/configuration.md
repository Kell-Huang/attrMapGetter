# Configuration

All non-styling tunables live in `config/settings.json`, grouped by
purpose: `hosts` (API / dataflow / auth hostnames), `endpoints` (URL
path templates and default login URL), `http` (timeouts, worker counts,
request pacing, retry policy), `paths` (auth, credentials, output,
saved-login, UI-state and style files), `login` (`max_steps`),
`validation` (`page_markers`: required overview HTML markers, defaults
`source-columns` and `intermediate-columns`; an export section is
detected when present) and `report` (file / sheet names,
`rulebox_summary_prefix` for the cross-channel workbook,
`write_workers` for parallel per-channel report writing,
`group_by_site` for the site subfolder layout, `rulebox_lists` for
long-list compaction thresholds and the `Rulebox Lists` sheet, and
timestamp format). `paths.ui_state_file` (default `config/ui_state.ini`)
is where the GUI remembers its Options card values, the **ACTIVE ONLY**
tree toggle, the **Site Rule Mapping Only** mode, window geometry and
splitter layout; delete it to reset the remembered UI. The window can
shrink to 960×640 (Options scrolls vertically when it does not fit) and
the Channels footer shows the live selected-channel count (channels that
will actually run, respecting **ACTIVE ONLY**). In the GUI, `Ctrl+F`
focuses the tree filter, `Ctrl+Enter` starts when enabled, `Esc` cancels
a running job and `Ctrl+L` opens **Sign in**.
Saved cookie `expires` values are client-side metadata only: the
`core.session` expiry helpers are diagnostic and never block a run or
trigger warnings; real session failures are detected from server
responses (401/403 or redirects to the login page). Relative paths in
`paths` are resolved against the
project root, not the process working directory, so the app can be
launched from any directory. The application name and version live in
`core/version.py` (currently `v0.5.0`) and feed both `main.py --version`
and the GUI header pill. Set `ATTRMAPGETTER_CONFIG` to load an alternative
settings file. Channels without an export section (4-column dataflows)
are supported end-to-end.

**Reload config** (Options card) re-reads the settings file (including an
`ATTRMAPGETTER_CONFIG` override) at runtime without restarting: the new
file is parsed and validated first and swapped atomically, so an unreadable
or malformed file — or an invalid derived value — leaves the previous
settings active and shows the error. Modules that cache values derived
from settings register `core.settings.on_reload` hooks and re-derive them
for subsequent runs (HTTP workers/timeouts/retries, focus pacing gate,
endpoints/hosts, report names and `rulebox_lists` thresholds,
`PipelineOptions` defaults, login limits and validation markers); path
settings are resolved on demand. The GUI updates its Output dir and
Split-by-site defaults only when you have not customised those fields,
re-reads credentials and rebuilds the API client when `hosts` or
`paths.credentials_file` change (if the token/API base URL changed or the
client was missing), re-checks the saved session only when
`paths.auth_file` changes, and always re-applies `style.qss`. The button
is blocked while a pipeline or login is running. The dialog lists the changed
dotted keys and any notes (kept custom output dir, reloaded client, ...).

Report writing is tuned under `report`:
- `write_workers` — worker processes for writing per-channel `.xlsx`
  files (default `0` = automatic: CPU count capped at 6 and at the
  number of successful channels; `1` writes serially). Building a
  workbook is CPU-bound, so processes are used instead of threads.
  Results keep the input order; if the process pool cannot start in the
  current launcher, writing falls back to serial automatically. Feeds are
  submitted one worker slot at a time: cancelling a run while reports are
  written lets in-flight feeds finish, skips feeds not started (marked
  `ERROR: cancelled`, not counted as failures and omitted from
  `_errors.xlsx`); the GUI log shows `[written] channel (id=...)` lines,
  its progress label shows `done / total channels` and the status capsule
  shows `Writing` (the CLI prints `[done/total] [status] ...`).
- `http.pipeline.parse_workers` — worker processes for parsing cached
  HTML pages (default `0` = automatic: CPU count capped at 6 and at the
  number of pages; `1` parses in-process). Fewer than 3 pages are parsed
  serially; if the pool cannot start, parsing falls back to serial
  automatically. Parser failures stay per-channel and keep the same
  `ERROR: parse failed: ...` messages as the serial path.
- `group_by_site` — default `true`: per-channel reports go into
  `reports/{project}/{site}/`. Set it to `false` to put them directly
  under `reports/{project}/` (filename collisions are still resolved
  inside that folder). The GUI exposes the same switch as **Split
  reports into site subfolders**, and the CLI as `--no-site-folders`.
  `Ruleboxes_summary` and `_errors.xlsx` always stay at the reports
  root.
- `rulebox_lists` — long-list compaction and storage settings:
  `sheet_name` (default `Rulebox Lists`), `param_names`
  (default `["search", "input", "search_values"]`), `min_values`
  (default `100`), `min_chars` (default `5000`; `0` disables the length
  check), `preview_values` (default `10`) and `preview_max_chars`
  (default `500`). A list-valued parameter is compacted in workbook cells
  when its value count exceeds `min_values` or its text length exceeds
  `min_chars`. Settings are read at process start; in the GUI the
  **Reload config** button re-applies edited values to the next run
  without a restart (other launch methods need a restart).
  Intermediate-stage long lists are site-level and
  written once per site into a shared `Rulebox Lists__{timestamp}.xlsx`
  (inside the site folder when `group_by_site` is on; in the project
  folder as `{site}__Rulebox Lists__{timestamp}.xlsx` when it is off).
  Each feed workbook's `Rulebox Lists` sheet keeps only its own
  export-stage lists. Compact blocks in cells show the `List Ref`
  (`L-…`) and a `Full list:` line pointing at the stored rows:
  intermediate lists show the shared site workbook's file name and
  sheet (`Full list: Rulebox Lists__{timestamp}.xlsx, sheet "Rulebox
  Lists"`), while export lists show only the sheet (`Full list: sheet
  "Rulebox Lists"`) because they live in the feed workbook itself.
  `Rulebox Lists` sheets are
  written by streaming the row XML directly into a small openpyxl
  template (same header, styles, frozen panes, autofilter and final
  sheet dimension), falling back to the regular openpyxl cell writer if
  streaming fails, so lists with hundreds of thousands of rows write in
  seconds rather than about a minute.
- The cross-channel `Ruleboxes_summary` workbook is streamed with
  openpyxl's write-only workbook, and all sheets reuse a small set of
  prebuilt style arrays instead of assigning font/alignment/border per
  cell, so tens of thousands of rows are not kept in memory while
  writing.

Focus-page and overview throughput is tuned under `http`:
- `focus_workers` — parallel workers fetching focus pages (current config: 10; also used as the default worker count for Twig focus fetches)
- `focus_min_interval` / `focus_max_interval` — process-wide random
  spacing between focus request starts (default 0.1–0.4 s, average
  0.25 s), so more workers do not create a fixed-cadence burst
- `focus_batch_pause_every` with `focus_batch_pause_min` /
  `focus_batch_pause_max` — pause all focus workers after every N
  requests for a random cooldown (default every 80 requests, 1–3 s)
- `focus_max_requests_per_minute` — hard ceiling over a rolling 60 s
  window on top of the interval/pause pacing (default 180; set 0 to
  disable), so raising `focus_workers` cannot exceed it
- `overview_workers` — parallel overview fetchers (default 3);
  each overview request waits a random
  `overview_request_delay_min`–`overview_request_delay_max` (default
  0.5–1.5 s)
- `rulebox_channel_workers` — legacy setting kept for config
  compatibility; rulebox enrichment now runs as one site-aware batch and
  HTTP concurrency is governed by the shared session pool, request gate
  and `focus_workers`
- `retry.jitter` — ± fraction applied to retry backoff waits (default
  0.2); `focus_max_retries` retries per focus page, and 429/503 responses
  honour `Retry-After` and pause every worker for the cooldown
- sessions are pooled and reused across channels, avoiding repeated
  TLS/connection setup on each new worker or channel
`config/credentials.json` stores only the API token (`productsup.token`).
All hostnames (API, dataflow, auth) come from `hosts` in
`config/settings.json`; legacy `base_url` / `dataflow_base_url` fields in
an older credentials file are ignored. The API host is
`https://platform-api.productsup.io` (the `platform.productsup.com` host
serves the web app shell, not the REST API).
