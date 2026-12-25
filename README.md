# attrMapGetter

Batch-fetch and parse Productsup dataflow attributes into one Excel
workbook per channel.

Pipeline: **select project/site/channel → fetch iframe HTML → parse
attributes (plus Twig references) → optionally fetch rulebox details →
write per-channel reports (plus an optional cross-channel Ruleboxes
summary)**, or one site-level Rule Mapping workbook when **Site Rule
Mapping Only** is enabled.

All network access is plain `requests` (no browser automation or
Playwright dependency).

---

## Architecture

### Layered design

```text
┌──────────────────────────────────────────────────────────────────────┐
│ UI LAYER (the only place allowed to print / input / touch Qt)        │
│                                                                      │
│ ui/gui.py                         PySide6 entry point (run)          │
│   - loads style.qss, opens the main window, starts the Qt loop       │
│   - re-exports legacy ui.gui names for compatibility                 │
│                                                                      │
│ ui/main_window.py                 AttrMapGetterWindow + _ApiWorker   │
│   - QTreeWidget (project → site → channel)                           │
│   - tri-state cascade, lazy load, debounced search (loaded nodes)    │
│   - Login button (email+password → OTP, password reset if required)  │
│   - "Remember password" option (Windows DPAPI-encrypted local file)  │
│   - Options card ("Refresh all caches" toggle / "Fetch rulebox       │
│     details" master toggle + optional intermediate stage + attrs     │
│     + Exact/Broad mode + "Site Rule Mapping Only" + out dir +        │
│     site-subfolder switch + Reload config / Caches ... buttons)      │
│   - Log card, progress bar, status (incl. Writing n/N, cancelled)    │
│   - Cancel at every stage (unloaded-node fetch, pipeline, writing)   │
│   - App icon on main window, login dialog and message boxes          │
│   - Re-login prompt only after real 401/403/login redirect           │
│   - Result dialogs: failed list + Retry failed / Open reports folder │
│                                                                      │
│ ui/login.py                       LoginWorker(QThread) / LoginDialog │
│   - drives core.login.LoginFlow off the GUI thread                   │
│   - saves/clears core.secret_store encrypted credentials             │
│   - shows "Login successful" dialog when cookies are saved           │
│                                                                      │
│ ui/preferences.py                 QSettings-backed GUI state         │
│   - saved Options card values, window geometry and splitter state    │
│                                                                      │
│ ui/cache_dialog.py                Cache manager dialog               │
│   - per-category file count/size; clears selected caches (busy guard)│
│                                                                      │
│ ui/widgets.py                     Reusable widgets                   │
│   - card/button factories, self-painted header band and login rail   │
│     (colours and numeral font from style.qss qproperty-* rules)      │
│                                                                      │
│ ui/theme.py                       App metadata & shared helpers      │
│   - app constants/version, icon, message boxes, tracking helper      │
│   - style.qss loader                                                 │
│                                                                      │
│ ui/worker.py                      PipelineWorker(QThread) wrapper    │
│   - runs core.pipeline.run off the GUI thread                        │
│   - emits: stage_changed / progress / rulebox_progress /             │
│            result_ready / warning / succeeded / failed               │
└───────────────────────────────┬──────────────────────────────────────┘
│ callbacks:
│ on_stage(str)
│ on_progress(done, total, sel, status)
│ on_result(ChannelResult)
│ on_rulebox_progress(done_feeds, total_feeds, done_requests, total_requests, message)
▼
┌──────────────────────────────────────────────────────────────────────┐
│ CORE                                                                 │
│                                                                      │
│ core/pipeline.py                  orchestrator                       │
│   ├─ calls fetcher.fetch_many()    (overview HTML)                   │
│   ├─ calls parser.parse_page()     (per channel, process pool for 3+)│
│   ├─ calls twig.apply_many()       (all channels in one focus batch) │
│   ├─ calls rulebox.apply_many()    (batched by site, optional)       │
│   └─ calls reporter.write_reports() (progress + cancellation)        │
│                                                                      │
│ core/fetcher.py                   requests + cookie session          │
│   - fetches the dataflow overview page with pu_auth.json cookies     │
│   - verifies source/intermediate/export markers                      │
│   - caches HTML to output/html/slimedit_{cid}.txt                    │
│   - retries transient failures; detects session expiry               │
│   - honours cancel_event between channels and retries                │
│                                                                      │
│ core/focus.py                     shared focus-page fetcher          │
│   - persistent Session pool keeps HTTP keep-alive connections warm   │
│   - global RequestGate: random interval + batch cooldown pauses      │
│   - bounded worker pool; 429/503 honour Retry-After for all workers  │
│   - retries transient network/HTTP failures with backoff             │
│                                                                      │
│ core/http_retry.py                shared retry helper                │
│   - retries transport errors and 408/425/429/5xx with backoff        │
│   - honours Retry-After and cancellation                             │
│                                                                      │
│ core/login.py                     Keycloak login state machine       │
│   - parses login forms, submits email/password/OTP via requests,     │
│     handles forced Keycloak password-reset (UPDATE_PASSWORD) steps   │
│   - writes browser-style storage_state JSON to pu_auth.json          │
│                                                                      │
│ core/secret_store.py              Encrypted saved password           │
│   - Windows DPAPI (user scope) encrypts email + password             │
│   - stores only ciphertext in config/saved_login.json                │
│                                                                      │
│ core/settings.py                  Central config loader              │
│   - reads config/settings.json (atomic reload + on_reload hooks)     │
│                                                                      │
│ core/cache.py                     Cache statistics / clearing        │
│   - html / twig / rulebox cache dirs under the output directory      │
│                                                                      │
│ core/parser.py                    thin wrapper around attInvestigator│
│   - bypasses AttrInvestigator.get_cur_dir() input()                  │
│   - returns (rows, has_export)                                       │
│                                                                      │
│ core/twig.py                      Text Template references           │
│   - fetches intermediate / export focus pages in one batch           │
│   - appends rows for Twig-referenced attributes                      │
│   - shares intermediate cache per site; export cache per channel     │
│                                                                      │
│ core/rulebox.py                   Applied rulebox details            │
│   - fetches focus/intermediate pages for attributes with ruleboxes   │
│   - parses boxes, parameters, scheduling, tags, groups               │
│   - caches results under output/cache/rulebox/                       │
│   - batches export pages per channel and deduplicates intermediate   │
│     pages per site; skips recently-empty intermediate pages briefly  │
│   - reports feed/request progress to the UI                          │
│                                                                      │
│ core/rulebox_lists.py             Per-site DB list-name cache        │
│   - caches POST action/get-columns blacklist names per site          │
│   - resolves list-from-db ids for report display (no expiry)         │
│                                                                      │
│ core/reporter.py                  openpyxl                           │
│   - one .xlsx per successful channel                                 │
│   - adds a Ruleboxes sheet when rulebox details were fetched         │
│   - cross-channel Ruleboxes summary workbook when any ruleboxes      │
│   - _errors.xlsx when any channel failed                             │
│                                                                      │
│ core/site_mapping.py              Site Rule Mapping report           │
│   - per-site 7-column mapping workbook (main chains only)            │
│   - wide Rulebox Lists sheet, one column per unique List Ref         │
│                                                                      │
│ core/api.py                       Productsup REST                    │
│   - GET /platform/v2/projects                                        │
│   - GET /platform/v2/projects/{pid}/sites                            │
│   - GET /platform/v2/sites/{sid}/channels                            │
│   - 401/403 → PuAuthError, others → PuHttpError, with retry          │
│                                                                      │
│ core/credentials.py               API token (hosts from settings)    │
│ core/session.py                   auth-file / session helpers        │
│ core/models.py                    dataclasses + defaults from config │
└───────────────────────────────┬──────────────────────────────────────┘
│ HTTPS / filesystem
▼
┌──────────────────────────────────────────────────────────────────────┐
│ EXTERNAL                                                             │
│                                                                      │
│ Productsup REST API               platform-api.productsup.io         │
│ Productsup dataflow page          dataflow.productsup.com            │
│ pu_auth.json                      cookies from the GUI Login button  │
└──────────────────────────────────────────────────────────────────────┘
```

### Directory structure
```text
attrMapGetter/
├── attInvestigator.py        Attribute parser engine
│
├── core/                     UI-agnostic functional layer
│   ├── __init__.py
│   ├── settings.py           Loads config/settings.json (+ atomic reload)
│   ├── cache.py              Cache statistics and clearing helpers
│   ├── models.py             Dataclasses + shared defaults
│   ├── credentials.py        Reads API token; hosts from settings
│   ├── api.py                Productsup REST client
│   ├── http_retry.py         Shared requests retry helper
│   ├── login.py              Keycloak login state machine (requests)
│   ├── secret_store.py       Windows DPAPI encrypted saved login
│   ├── session.py            Auth-file helpers
│   ├── focus.py              Shared focus-page fetcher
│   ├── fetcher.py            requests overview HTML fetcher
│   ├── parser.py             Thin wrapper around attInvestigator
│   ├── twig.py               Text Template reference resolver
│   ├── rulebox.py            Applied rulebox parser + cache
│   ├── rulebox_lists.py      Per-site DB list-name cache
│   ├── reporter.py           Excel report writer
│   ├── site_mapping.py       Site Rule Mapping Only report writer
│   ├── version.py            Single source of truth for APP_NAME / APP_VERSION
│   └── pipeline.py           fetch → parse → twig → rulebox → report
│
├── ui/                       Interaction layer
│   ├── __init__.py
│   ├── worker.py             QThread wrapper around pipeline.run
│   ├── gui.py                PySide6 entry point (run) + legacy re-exports
│   ├── main_window.py        AttrMapGetterWindow + API worker thread
│   ├── cache_dialog.py       Cache manager dialog (sizes + clear)
│   ├── preferences.py        QSettings-backed UI state (config/ui_state.ini)
│   ├── login.py              LoginWorker + two-step LoginDialog
│   ├── widgets.py            Card/button factories, header band, login rail
│   ├── theme.py              App constants, icons, message boxes, QSS loader
│   ├── cli.py                Terminal menu
│   └── icons/
│       ├── app.ico           Multi-size app/window/message-box icon
│       ├── app.png           App icon PNG fallback (512px)
│       ├── arrow_down.svg
│       ├── arrow_right.svg
│       ├── check.svg
│       ├── check_light.svg
│       ├── sliders.svg
│       ├── terminal.svg
│       └── tree.svg
│
├── main.py                   Entry point
├── CHANGELOG.md              Release history (Keep a Changelog style)
├── .github/
│   └── workflows/
│       └── tests.yml         CI: unittest on Ubuntu + Windows (Python 3.13)
├── style.qss                 Unified stylesheet: main window and login dialog
│                             share one warm-paper / ink / burnt-orange theme,
│                             with qproperty palettes for self-painted widgets
│                             (login brand rail, main header band, step ticks)
├── requirements.txt          requests / openpyxl / PySide6
├── Pipfile / Pipfile.lock
├── tests/                    Offline unittest suite (stdlib, no extra deps)
│
├── config/
│   ├── settings.json         Hosts, endpoints, HTTP tuning, paths, report names
│   ├── credentials.json      API token only (gitignored)
│   └── saved_login.json      DPAPI-encrypted saved password (gitignored)
├── pu_auth.json              Created by the GUI Login button
└── output/
    ├── html/
    │   └── slimedit_{channel_id}.txt          Per-channel HTML cache
    ├── cache/
    │   ├── twig/
    │   │   ├── export/{channel_id}.json       Export-stage Twig cache (per channel)
    │   │   └── intermediate/site_{site_id}.json Intermediate-stage Twig cache (per site)
    │   └── rulebox/
    │       ├── export/{channel_id}.json       Export-stage rulebox cache
    │       ├── intermediate/
    │       │   ├── site_{site_id}.json        Intermediate-stage cache
    │       │   └── site_{site_id}.empty.json  Recently empty intermediate pages (24h TTL)
    │       └── lists/site_{site_id}.json      Database list names cache (no expiry)
    └── reports/
        ├── {project}/{site}/{name}__{timestamp}.xlsx Per-channel (default layout;
        │                                             {project}/{name}__... when
        │                                             group_by_site is off; adds
        │                                             a Rulebox Lists sheet for
        │                                             export long lists)
        ├── {project}/{site}/Rulebox Lists__{timestamp}.xlsx
        │                                             Shared intermediate lists,
        │                                             one per site (flat layout:
        │                                             {site}__Rulebox Lists__...)
        ├── Ruleboxes_summary__{timestamp}.xlsx Cross-channel ruleboxes (if any)
        ├── {project}/{site}/{site_name}_ruleboxes_{timestamp}.xlsx
        │                                             Site Rule Mapping Only
        │                                             mode (one per site;
        │                                             7-column mapping sheet
        │                                             + Rulebox Lists)
        └── _errors.xlsx                       Only when some channels failed
```

### Configuration

All non-styling tunables live in `config/settings.json`, grouped by
purpose: `hosts` (API / dataflow / auth hostnames), `endpoints` (URL
path templates and default login URL), `http` (timeouts, worker counts,
request pacing, retry policy), `paths` (auth, credentials, output,
saved-login, UI-state and style files), `login` (`max_steps`),
`validation` (required HTML markers:
`source-columns` and `intermediate-columns`; an export section is
detected when present) and `report` (file / sheet names,
`rulebox_summary_prefix` for the cross-channel workbook,
`write_workers` for parallel per-channel report writing,
`group_by_site` for the site subfolder layout, `rulebox_lists` for
long-list compaction thresholds and the `Rulebox Lists` sheet, and
timestamp format). `paths.ui_state_file` (default `config/ui_state.ini`)
is where the GUI remembers its Options card values, the **ACTIVE ONLY**
tree toggle, the **Site Rule Mapping Only** mode, window geometry and
splitter layout; delete it to reset the remembered UI.
Saved cookie `expires` values are client-side metadata only: the
`core.session` expiry helpers are diagnostic and never block a run or
trigger warnings; real session failures are detected from server
responses (401/403 or redirects to the login page). Relative paths in
`paths` are resolved against the
project root, not the process working directory, so the app can be
launched from any directory. The application name and version live in
`core/version.py` (currently `v0.4.0`) and feed both `main.py --version`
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
`PipelineOptions` defaults, `paths.*`, login limits); the GUI updates its
Output dir and Split-by-site defaults only when you have not customised
those fields, rebuilds the API client / re-checks the session when
`hosts` or `paths` changed, and re-applies `style.qss`. The button is
blocked while a pipeline or login is running. The dialog lists the changed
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
  `_errors.xlsx`) and reports `Writing {done}/{total}` progress to the GUI
  log/status.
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

### Usage

- Login (GUI): click **Login**, enter email + password, then the
  authenticator OTP. Press **Enter** to submit the active step from any
  field (or from the verification-method picker); validation errors
  highlight the failing field. If the platform's suspicious-login
  protection forces a password reset (Keycloak `UPDATE_PASSWORD`), the
  dialog switches to a **Reset password** panel; enter and confirm the
  new password to continue. Keep **Remember password on this computer**
  checked to store the password encrypted with Windows DPAPI in
  `config/saved_login.json` (the new password replaces the old one after
  a reset); it is pre-filled on the next login. Uncheck it on a
  successful login to delete the saved password. The dialog's dark brand
  rail tracks the current step and its OTP field accepts codes with or
  without spaces. Login starts and is verified on the dataflow root
  (`endpoints.login_default_url`, default
  `https://dataflow.productsup.com/`), independent of any selected or
  existing channel. After Keycloak authentication, landing on any
  non-auth ProductsUp page (HTTP < 500, no Keycloak login form) with a
  Dataflow session cookie (`PHPSESSID`) saves the session; Keycloak
  cookies alone are not accepted and overview page markers are not
  required. If the landing page returns HTTP 401/403/404 while `PHPSESSID`
  is present, the cookies are still saved and the message notes the
  limited access (`Signed in, but landing page returned HTTP <code> (no
  access to <url>)`); without any login cookie the error is `Signed in,
  but no access to <url> (HTTP <code>)`, and with Keycloak cookies but no
  `PHPSESSID` it is `Signed in, but no dataflow session cookie was set`.
  Wrong passwords, unfinished OTP and password-reset steps stay on the
  auth host and are reported as before.
- GUI: `python main.py`. **Cancel** is honoured at every stage: while
  channels of unloaded tree nodes are being fetched (the pipeline does
  not start), during the HTTP / rulebox / Twig stages, and while reports
  are written (in-flight feeds finish, feeds not started are skipped and
  shown as `cancelled`, the status bar shows `Writing n/N`). Cancelled
  runs are reported apart from failures in the log, status bar and result
  dialog; report-writer warnings such as Excel cell truncation appear in
  the log panel as `[WARN]` lines. The success and all-failed result
  dialogs offer an **Open reports folder** button that opens the reports
  directory in the OS file manager; when channels failed, the dialog also
  lists them (name, id and error; up to 10 entries, the rest are in
  `_errors.xlsx`) and offers **Retry failed**, which re-runs only the
  failed selections with the same options as the original run (cancelled
  channels are not retried). The channel search is debounced (200 ms) and
  filters only nodes already loaded in the tree (expand a project/site
  first to load its children; the placeholder and tooltip say so).
  Under the search field, the **ACTIVE ONLY** toggle hides inactive
  channels in the tree and excludes them from the next run: checking a
  site/project still cascades as usual, but inactive channels are skipped
  when the run starts and while unloaded nodes are expanded (turning the
  toggle off brings back their check states unchanged). It combines with
  the search box (searching does not reveal hidden inactive channels),
  applies to channels loaded after the toggle is switched on, and the
  footer hint shows how many inactive channels are hidden; the setting is
  remembered in `config/ui_state.ini` and can be enabled at launch with
  `--active-only`.
  **Refresh all caches (HTML + Twig + rulebox)** bypasses all three caches
  and is equivalent to the CLI `--refresh` flag. The Options card also has
  **Site Rule Mapping Only** (remembered in `config/ui_state.ini`, off by
  default; no CLI switch): instead of per-channel reports, writing produces
  one workbook per site at
  `reports/{project}/{site}/{site_name}_ruleboxes_{timestamp}.xlsx`. Its
  first sheet (`{site_name}`) has 7 columns — `feed name`, `link` (the
  channel's destination URL, `Channel.url`), `Export attribute`, `rules`,
  `Intermediate attribute`, `rules`, `Import attribute` — with one row per
  retained main-connection chain (Export ← Main/Warning Intermediate ←
  Main/Warning Import; Sub/Twig/Error edges are never shown). Missing
  imports show `NOT MAPPED` (placeholder `[Column not defined]` names are
  kept as-is), missing rulebox details show `/`, and rows lacking an Export
  or a Main/Warning Intermediate are dropped. `Rulebox attrs` +
  Exact/Broad also filter retained chains (matching Export or
  Intermediate) and form the no-rule suffix
  `{channel_name} - no related {first 10 attrs joined by ", "} rule(s)`
  (red bold column A only, B–G empty; with no attrs filter just the
  channel name). Retained chains fetch both Export and Intermediate
  ruleboxes even when "Also intermediate-stage ruleboxes" is unchecked;
  when "Fetch rulebox details" itself is off every rules cell is `/`.
  Long lists are stored once per site in a wide `Rulebox Lists` sheet: one
  `List Ref L-...` column per unique ref with its values below, and
  `Full list:` points at the sheet and column (overflow values/columns
  continue in `Rulebox Lists (2)` etc.). Same-feed rows merge column A and
  the sheet uses the reference styling (orange/green headers, red no-rule
  feeds, wrapped centered rules, no borders, autofilter). Per-channel
  reports, `Ruleboxes`, `Ruleboxes_summary` and shared list workbooks are
  skipped in this mode; `_errors.xlsx` is still written.
  The last Options card
  values (out dir, refresh, split by site, rulebox switches/attrs/match)
  and the window/splitter layout are saved to `config/ui_state.ini` on
  close and restored on the next launch; non-default CLI flags (such as
  `--out`, `--refresh`, `--rulebox`) override the remembered values for
  that launch. **Caches ...** opens the Cache manager: it lists the
  Overview HTML, Twig and Rulebox cache categories under the current
  Output dir with file counts and sizes (plus a total), can open the
  output folder, and clears the selected categories after a confirmation
  that spells out what will be deleted; reports are never touched and
  the Clear button is disabled while a pipeline or channel fetch is
  running (and clearing the rulebox cache also drops the in-process
  empty-result and list-name caches; list names are fetched once per
  site from `POST /action/get-columns` and never expire). **Reload config**
  re-reads `config/settings.json` at runtime (see Configuration).
- Session failure handling: saved cookie `expires` values are not used to
  block Start or print expiry warnings (the client-side value does not
  predict server-side session validity; `core/session.py` expiry helpers
  remain diagnostic only). When a run actually hits an auth failure —
  channel errors with 401/403/unauthorized, or focus/overview warnings
  about a login redirect/session expired — the GUI asks **Login again
  now?** at the end of the run; the CLI prints no session-cookie notice.
- CLI menu: `python main.py --ui cli`. The CLI reuses `pu_auth.json`
  written by the GUI login; if it is missing or the server rejects it,
  click **Login** in the GUI first. Add `--active-only` to list and select active channels
  only (inactive channels are filtered out of each site's list; a site
  with none prints `No active channels in this site.`); with the GUI the
  same flag switches the **ACTIVE ONLY** tree toggle on for that launch.
  Its final summary reports cancelled channels separately (`Done: S
  succeeded, C cancelled, F failed.`), and it exits with `0` only when
  nothing failed or was cancelled.
- Rulebox details:
  - `python main.py --rulebox` — export-stage ruleboxes (adds a
    `Ruleboxes` sheet to each channel report)
  - `python main.py --rulebox --rulebox-intermediate` — include
    intermediate-stage ruleboxes (slower, prints a warning)
  - `python main.py --rulebox --rulebox-attrs attr_a,attr_b` — limit to
    specific attributes (`--rulebox-attrs` requires `--rulebox` or
    `--rulebox-intermediate`). Matching is case-insensitive exact by
    default; add `--rulebox-attr-match broad` to match any substring
    (e.g. `attr` matches `Attr A`). The GUI exposes the same mode as
    Exact / Broad (contains) next to **Rulebox attrs**.
  - When at least one rulebox is retrieved, a cross-channel
    `Ruleboxes_summary__{timestamp}.xlsx` is also written to the root of
    `output/reports`. It has one `Ruleboxes` sheet (one row per rulebox)
    with `Project` / `Project ID` / `Site` / `Site ID` / `Feed` /
    `Channel ID` columns ahead of the regular Ruleboxes columns; channel
    reports stay in their project/site subfolders
    (`reports/{project}/{site}/`) unless site subfolders are turned off
    (GUI checkbox **Split reports into site subfolders**, CLI
    `--no-site-folders`, or `report.group_by_site: false`), in which case
    they are written directly under `reports/{project}/`. If two sites
    under one project share a name, the later one gets `__{site_id}`
    appended to its folder name; channel filename collisions are
    resolved within each destination folder.
  - Each Ruleboxes sheet has one row per applied rulebox: `Rulebox Title`
    holds the card title (ready for filtering) and `Detailed Rulebox`
    combines that title with its `Label: value` parameter lines; there is
    no separate Parameters column.
  - When rulebox details are available, the first sheet of each channel
    report replaces its `Rule` (intermediate) and `Export Rule` cells with
    the corresponding `Detailed Rulebox` text (multiple boxes separated by
    a blank line); cells without retrieved boxes keep the original
    overview titles. To keep the information the overview rule text
    carries, a column with several boxes numbers them (`1.Title`, like
    `rank_rules`) and paused boxes show `(🚫Paused)` after the title; a
    single box stays unnumbered. The per-channel `Ruleboxes` sheet (which
    has separate Order/Status columns) and the cross-channel summary
    workbook are still written.
  - Long list-valued rulebox parameters (`search`, `input`,
    `search_values` by default; newline-separated values, more than
    `min_values` values or over `min_chars` characters — defaults 100
    values / 5000 chars from `report.rulebox_lists` in
    `config/settings.json`) are not dumped into cells. The main sheet,
    the per-channel `Ruleboxes` sheet and the summary show a compact
    block instead: value count, character count, `List Ref: L-…`, a
    `Full list:` location line, the first `preview_values` values
    (default 10, preview text capped at `preview_max_chars` = 500
    characters) and the remaining count (`… (+N more)`). For
    intermediate lists the location line names the shared site workbook
    and sheet (`Full list: Rulebox Lists__{timestamp}.xlsx, sheet
    "Rulebox Lists"`); for export lists it names only the sheet
    (`Full list: sheet "Rulebox Lists"`) in the feed's own workbook.
    Full values are stored row-by-row in `Rulebox Lists` sheets with
    columns: `List Ref` (`L-` + content hash), `Param`, `Stage`,
    `Attribute`, `Order`, `Rulebox`, `Box ID`, `PID`, `Index` (1-based)
    and `Value`; a list used by several ruleboxes gets one block of rows
    per usage.
    Intermediate-stage lists are shared per site: they are written once
    to `Rulebox Lists__{timestamp}.xlsx` in the site folder (or
    `{site}__Rulebox Lists__{timestamp}.xlsx` in the project folder when
    `group_by_site` is off), deduplicated across the site's feeds. Each
    feed workbook's `Rulebox Lists` sheet (appended after `Ruleboxes`,
    the 4th sheet when an export section exists; skipped when the feed
    has no export long list) keeps only its own export-stage lists.
    Both list sheets write their rows as streamed sheet XML (same
    values, styles, frozen header and autofilter as the rest of the
    report) so very long lists stay fast; streaming failures fall back
    to the regular cell writer. `Ruleboxes_summary` keeps compact
    previews only and does not store the full lists. Short lists keep
    the inline `Label: value` rendering, and cells are only clipped with
    the `⚠ TRUNCATED` warning below when non-list text still exceeds the
    Excel cell limit.
  - Excel limits a cell to 32,767 characters. Cells that would exceed it
    (normally `Detailed Rulebox`) are clipped with an English first-line
    warning (`⚠ TRUNCATED: Excel cell limit is 32,767 chars; original …
    omitted …`) and highlighted in the warning colours (`FFF2CC` fill,
    `7F6000` text); the `… [truncated N chars]` marker stays at the end.
    Main-sheet detail cells that combine several ruleboxes list every
    title in the warning line (`Ruleboxes in this cell: 1.… | 2.…`), so a
    huge first entry cannot hide later titles; the separate `Rulebox
    Title` columns on the `Ruleboxes` and summary sheets are not clipped
    in practice. Report writing logs one `[WARN]` line per affected
    channel, one for the summary workbook when needed, and a total line
    (printed by the CLI and forwarded to the GUI log panel). The omitted
    text itself is not stored in the workbook.
  - Rulebox retrieval now batches all selected channels: export focus
    pages are fetched per channel, while intermediate focus pages are
    deduplicated per `(site, attribute)` across all feeds in the run
    (first feed's channel id is used for the URL). Empty intermediate
    pages (no rulebox containers, e.g. unconnected custom intermediate
    columns) are remembered for 24 hours in a per-site
    `site_{site_id}.empty.json` sidecar, so other feeds and later runs do
    not retry them; `--refresh` bypasses that cache, and a successful parse
    removes the entry. Intermediate cache keys, pending dedup keys and empty
    sidecar keys are lower-cased, so attribute casing differences between
    feeds or between report titles and focus-page titles reuse the same
    entry (legacy mixed-case caches are normalized on load and re-save).
    Focus requests stream from one continuous pool: completed futures are
    released as their page is consumed, so there is no chunk barrier and
    memory stays bounded by in-flight requests (not by the batch size).
    Pacing and concurrency are unchanged (shared gate + session pool +
    `focus_workers`). Export/site caches are checkpointed every 15 seconds
    during the run, so stopping a long batch keeps pages finished so far,
    and empty-page diagnostics reuse the already parsed DOM instead of
    parsing the page a second time.
    GUI/CLI show `feeds x/total` and `rulebox requests y/total` progress
    (with rulebox log lines mirrored to the GUI log).
  - Focus-page parsing keeps every frontend id/class/attribute contract in
    one selector table in `core.rulebox` and walks a parsed DOM instead of
    slicing HTML with tag-counting regexes; the DOM retains only the target
    rulebox lists and column-title rows. Empty parses log structural
    diagnostics, and `tests/fixtures/rulebox_focus_golden.html` covers the
    expected markup shape.
  - `--refresh` (GUI **Refresh all caches (HTML + Twig + rulebox)**)
    bypasses the overview HTML, Twig (intermediate + export) and rulebox
    (intermediate + export + empty-result) caches. Twig intermediate
    caches are shared per site, so refresh clears each site's
    intermediate Twig cache at most once per run and later channels reuse
    the fresh templates. Old unversioned Twig caches are ignored and
    rebuilt automatically.

### Report columns and connections

The first sheet of every channel report inserts connection columns without
changing the internal row layout (other sheets, `Allow Column Filter` and
rulebox row references keep using the original 6/4-column rows):

- 6-column dataflows:
  `Import | Import Connection | Rule | Intermediate | Export Connection | Export Rule | Export | Data Source`
- 4-column dataflows:
  `Import | Import Connection | Rule | Intermediate | Data Source`

Connection values:

- `Main` — first entry of the target column's explicit `connection`
  attribute (the ordered upstream field-id list on its own `<li>`, with a
  fallback to the `connection-input` div when the list is only stored
  there; source columns read their `connection-output` list the same way).
- `Sub` — any later upstream entry. Edges that the overview only lists in
  the source column's downstream `connection-output` list (for example a
  source referenced by a rulebox while absent from the target's own list)
  are also drawn by the frontend as non-main lines, so they are labelled
  `Sub`.
- `Warning Connection` — the source attribute disappeared from the data
  source (`[Column not defined]`) or its field id is unresolved; the
  overview still draws that line in red.
- `Error Connection` — the overview lists connection(s) into this column
  but the fetched rulebox focus page for that target was confirmed to
  contain no ruleboxes (current fetch parse or the persisted empty-result
  cache). Network/HTTP failures do not trigger this label; without rulebox
  retrieval enabled no target is known to be empty, so only Main/Sub/
  Warning are shown.
- `Twig Reference` — synthetic row appended by `core.twig` for a Text
  Template reference. It is applied only to the synthetic edge (the pair
  absent from the parsed graph); any real edge the row carries keeps its
  Main/Sub/Warning/Error label.
- `—` — no upstream attribute on that side of the row (blank import /
  intermediate / export cell), or connection analysis was unavailable.

Styling: `Sub` cells get a light blue fill, `Warning Connection` light
amber, and `Error Connection` light red; existing Twig row green fill and
orphan purple fills are unchanged. Connection parsing is pure HTML parsing
(no requests), so it also works for manually saved/pasted overview pages.
The map is attached to `ChannelResult.connections`; confirmed empty
targets are collected on `ChannelResult.empty_ruleboxes`.

### Tests

The offline unit test suite uses only Python's standard library `unittest` (no network, credentials, or extra dependencies required):

```bash
python -m unittest discover -s tests -t . -v
```

The same suite runs in GitHub Actions on Ubuntu and Windows with Python
3.13 (`.github/workflows/tests.yml`, on pushes to `main`, pull requests
and manual dispatch). Linux runners install the Qt runtime libraries so
the offscreen GUI tests run there too; Windows runners additionally
exercise the DPAPI saved-password tests.

It covers settings/path resolution, credentials and token redaction, HTTP retry and focus pacing, overview fetching/marker validation, 4- and 6-column Twig augmentation, per-site shared Twig caching and batched cross-channel Twig enrichment, selector-based rulebox parsing with structural diagnostics and a golden focus fixture, explicit `<li>` connection parsing with Main/Sub/Warning/Error/Twig connection columns in the first sheet, exact/broad attribute matching, batched rulebox retrieval with per-site intermediate deduplication, persisted negative caching and progress callbacks, parallel HTML parsing (pool results and serial fallback), 4- and 6-column report writing including Detailed Rulebox replacement in the first sheet, long-list compaction with `List Ref` / `Full list:` hints, shared per-site and per-feed export `Rulebox Lists` sheets (site-folder and flat layouts, deduplication, all-cancelled sites), the streamed row-XML list writer (openpyxl parity with special characters, flush boundary, truncation warning, fallback), Excel cell-limit truncation warnings and highlights, write progress/cancellation ordering and skipped feeds, per-channel Ruleboxes sheets and the cross-channel Ruleboxes summary workbook, Keycloak login form classification and forced password-reset submission, pipeline orchestration, CLI argument wiring and cancellation summary, GUI option controls, saved UI state restore/override/save, the ACTIVE ONLY tree filter (chip state/icon, inactive hiding, search interplay, hint readout, selection and unloaded-node exclusion, skipped-channel log, persistence), debounced loaded-node search, diagnostic session-cookie expiry helpers, server-auth-failure detection and re-login prompt, rulebox progress display, cancelling while unloaded channels are fetched, cancelled-run dialogs and statuses, result-dialog report-folder action, failed-channel listing and retry-failed queueing, multi-action message-box helper, cache statistics/clearing and the Cache manager dialog (selection, confirmation, busy guard, partial deletion errors, button-fit sizing), atomic settings reload with rollback on invalid files/values and module/option refreshers, the GUI Reload config flow (default updates, kept custom out dir, error handling, busy guard, API client and auth-file refresh), login reset panel, application/message-box icon wiring and GUI module re-exports (offscreen), no CLI session-cookie notice, CLI `--active-only` parsing and channel filtering, Site Rule Mapping Only chain construction/filtering (Main/Warning edges, `NOT MAPPED`, placeholder names, no-rule suffixes), the per-site mapping workbook (7-column layout, merged feeds, links, styles, wide deduplicated `List Ref` columns, sheet/column splitting, truncation, cancellation, error workbook), the rulebox target narrowing for retained chains, and Windows DPAPI saved-password storage. GUI tests set `QT_QPA_PLATFORM=offscreen` automatically; DPAPI tests run on Windows and are skipped elsewhere.

### 😖say good byeeeeee to tedious investigationnnnnnn

### Please remember to run `python -m pip install -r requirements.txt` first.
