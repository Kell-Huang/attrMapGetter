# attrMapGetter

Batch-fetch and parse Productsup dataflow attributes into one Excel
workbook per channel.

Pipeline: **select project/site/channel → fetch iframe HTML → parse
attributes (plus Twig references) → optionally fetch rulebox details →
write per-channel reports (plus an optional cross-channel Ruleboxes
summary)**.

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
│   - tri-state cascade, lazy loading, search                          │
│   - Login button (email+password → OTP, password reset if required)  │
│   - "Remember password" option (Windows DPAPI-encrypted local file)  │
│   - Options card (refresh / "Fetch rulebox details" master toggle    │
│     + optional intermediate stage + rulebox attrs + Exact/Broad mode │
│     + out dir + site-subfolder switch)                               │
│   - Log card, progress bar, status                                   │
│   - App icon on main window, login dialog and message boxes          │
│                                                                      │
│ ui/login.py                       LoginWorker(QThread) / LoginDialog │
│   - drives core.login.LoginFlow off the GUI thread                   │
│   - saves/clears core.secret_store encrypted credentials             │
│   - shows "Login successful" dialog when cookies are saved           │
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
│            result_ready / succeeded / failed                         │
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
│   ├─ calls parser.parse_html()     (per channel)                     │
│   ├─ calls twig.apply_one()        (per channel, Text Template refs) │
│   ├─ calls rulebox.apply_many()    (batched by site, optional)       │
│   └─ calls reporter.write_reports()                                  │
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
│   - reads config/settings.json (hosts, endpoints, http, paths, ...)  │
│                                                                      │
│ core/parser.py                    thin wrapper around attInvestigator│
│   - bypasses AttrInvestigator.get_cur_dir() input()                  │
│   - returns (rows, has_export)                                       │
│                                                                      │
│ core/twig.py                      Text Template references           │
│   - fetches intermediate / export focus pages                        │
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
│ core/reporter.py                  openpyxl                           │
│   - one .xlsx per successful channel                                 │
│   - adds a Ruleboxes sheet when rulebox details were fetched         │
│   - cross-channel Ruleboxes summary workbook when any ruleboxes      │
│   - _errors.xlsx when any channel failed                             │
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
│   ├── settings.py           Loads config/settings.json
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
│   ├── reporter.py           Excel report writer
│   ├── version.py            Single source of truth for APP_NAME / APP_VERSION
│   └── pipeline.py           fetch → parse → twig → rulebox → report
│
├── ui/                       Interaction layer
│   ├── __init__.py
│   ├── worker.py             QThread wrapper around pipeline.run
│   ├── gui.py                PySide6 entry point (run) + legacy re-exports
│   ├── main_window.py        AttrMapGetterWindow + API worker thread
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
    │       └── intermediate/
    │           ├── site_{site_id}.json        Intermediate-stage cache
    │           └── site_{site_id}.empty.json  Recently empty intermediate pages (24h TTL)
    └── reports/
        ├── {project}/{site}/{name}__{timestamp}.xlsx Per-channel (default layout;
        │                                             {project}/{name}__... when
        │                                             group_by_site is off)
        ├── Ruleboxes_summary__{timestamp}.xlsx Cross-channel ruleboxes (if any)
        └── _errors.xlsx                       Only when some channels failed
```

### Configuration

All non-styling tunables live in `config/settings.json`, grouped by
purpose: `hosts` (API / dataflow / auth hostnames), `endpoints` (URL
path templates and default login URL), `http` (timeouts, worker counts,
request pacing, retry policy), `paths` (auth, credentials, output,
saved-login and style files), `login`, `validation` (required HTML
markers: `source-columns` and `intermediate-columns`; an export section
is detected when present) and `report` (file / sheet names,
`rulebox_summary_prefix` for the cross-channel workbook,
`write_workers` for parallel per-channel report writing,
`group_by_site` for the site subfolder layout, and timestamp
format). Relative paths in `paths` are resolved against the project
root, not the process working directory, so the app can be launched
from any directory. The application name and version live in
`core/version.py` (currently `v0.2.0`) and feed both `main.py --version`
and the GUI header pill. Set `ATTRMAPGETTER_CONFIG` to load an alternative
settings file. Channels without an export section (4-column dataflows)
are supported end-to-end.

Report writing is tuned under `report`:
- `write_workers` — worker processes for writing per-channel `.xlsx`
  files (default `0` = automatic: CPU count capped at 6 and at the
  number of successful channels; `1` writes serially). Building a
  workbook is CPU-bound, so processes are used instead of threads.
  Results keep the input order; if the process pool cannot start in the
  current launcher, writing falls back to serial automatically.
- `group_by_site` — default `true`: per-channel reports go into
  `reports/{project}/{site}/`. Set it to `false` to put them directly
  under `reports/{project}/` (filename collisions are still resolved
  inside that folder). The GUI exposes the same switch as **Split
  reports into site subfolders**, and the CLI as `--no-site-folders`.
  `Ruleboxes_summary` and `_errors.xlsx` always stay at the reports
  root.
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
  without spaces.
- GUI: `python main.py`
- CLI menu: `python main.py --ui cli`. The CLI reuses `pu_auth.json`
  written by the GUI login; if it is missing or expired, click **Login**
  in the GUI first.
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
  - `--refresh` re-fetches cached HTML; rulebox/Twig caches are separate.
    Twig intermediate caches are shared per site, so refresh clears each
    site's intermediate Twig cache at most once per run and later channels
    reuse the fresh templates. Old unversioned Twig caches are ignored and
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

It covers settings/path resolution, credentials and token redaction, HTTP retry and focus pacing, overview fetching/marker validation, 4- and 6-column Twig augmentation and per-site shared Twig caching, selector-based rulebox parsing with structural diagnostics and a golden focus fixture, explicit `<li>` connection parsing with Main/Sub/Warning/Error/Twig connection columns in the first sheet, exact/broad attribute matching, batched rulebox retrieval with per-site intermediate deduplication, persisted negative caching and progress callbacks, 4- and 6-column report writing including Detailed Rulebox replacement in the first sheet, per-channel Ruleboxes sheets and the cross-channel Ruleboxes summary workbook, Keycloak login form classification and forced password-reset submission, pipeline orchestration, CLI argument wiring, GUI option controls, rulebox progress display, login reset panel, application/message-box icon wiring and GUI module re-exports (offscreen), and Windows DPAPI saved-password storage. GUI tests set `QT_QPA_PLATFORM=offscreen` automatically; DPAPI tests run on Windows and are skipped elsewhere.

### 😖say good byeeeeee to tedious investigationnnnnnn

### Please remember to run `python -m pip install -r requirements.txt` first.
