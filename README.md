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
│ ui/gui.py                         PySide6 main window                │
│   - QTreeWidget (project → site → channel)                           │
│   - tri-state cascade, lazy loading, search                          │
│   - Login button (email+password → OTP, password reset if required)  │
│   - "Remember password" option (Windows DPAPI-encrypted local file)  │
│   - Options card (refresh / "Fetch rulebox details" master toggle    │
│     + optional intermediate stage + rulebox attrs + Exact/Broad mode │
│     + out dir)                                                       │
│   - Log card, progress bar, status                                   │
│   - App icon on main window, login dialog and message boxes          │
│                                                                      │
│   LoginWorker(QThread) / LoginDialog                                 │
│   - drives core.login.LoginFlow off the GUI thread                   │
│   - saves/clears core.secret_store encrypted credentials             │
│   - shows "Login successful" dialog when cookies are saved           │
│                                                                      │
│   PipelineWorker(QThread)                                            │
│   - runs core.pipeline.run off the GUI thread                        │
│   - emits: stage_changed / progress / result_ready /                 │
│            succeeded / failed                                        │
│                                                                      │
│ ui/cli.py                         Terminal menu                      │
│   - lists projects/sites/channels                                    │
│   - accepts 1,3,5 / 1-4 / all / empty                                │
│   - calls core.pipeline.run synchronously                            │
│   - warns when intermediate-stage ruleboxes are enabled              │
│                                                                      │
│ ui/worker.py                      QThread wrapper (single-use)       │
└───────────────────────────────┬──────────────────────────────────────┘
│ callbacks:
│ on_stage(str)
│ on_progress(done, total, sel, status)
│ on_result(ChannelResult)
▼
┌──────────────────────────────────────────────────────────────────────┐
│ CORE                                                                 │
│                                                                      │
│ core/pipeline.py                  orchestrator                       │
│   ├─ calls fetcher.fetch_many()    (overview HTML)                   │
│   ├─ calls parser.parse_html()     (per channel)                     │
│   ├─ calls twig.apply_one()        (per channel, Text Template refs) │
│   ├─ calls rulebox.apply_one()     (channels concurrently, optional) │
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
│   - merges shared intermediate cache safely across channels          │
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
│   └── pipeline.py           fetch → parse → twig → rulebox → report
│
├── ui/                       Interaction layer
│   ├── __init__.py
│   ├── worker.py             QThread wrapper around pipeline.run
│   ├── gui.py                PySide6 main window
│   ├── cli.py                Terminal menu
│   └── icons/
│       ├── app.ico           Multi-size app/window/message-box icon
│       ├── app.png           App icon PNG fallback (512px)
│       ├── arrow_down.svg
│       ├── arrow_right.svg
│       ├── check.svg
│       ├── sliders.svg
│       ├── terminal.svg
│       └── tree.svg
│
├── main.py                   Entry point
├── style.qss                 Unified stylesheet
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
    │       └── intermediate/site_{site_id}.json Intermediate-stage cache
    └── reports/
        ├── {project}/{name}__{timestamp}.xlsx One file per successful channel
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
`rulebox_summary_prefix` for the cross-channel workbook, and timestamp
format). Relative paths in `paths` are resolved against the project
root, not the process working directory, so the app can be launched
from any directory. Set `ATTRMAPGETTER_CONFIG` to load an alternative
settings file. Channels without an export section (4-column dataflows)
are supported end-to-end.

Focus-page and overview throughput is tuned under `http`:
- `focus_workers` — parallel workers fetching focus pages (default 6)
- `focus_min_interval` / `focus_max_interval` — process-wide random
  spacing between focus request starts (default 0.1–0.4 s, average
  0.25 s), so more workers do not create a fixed-cadence burst
- `focus_batch_pause_every` with `focus_batch_pause_min` /
  `focus_batch_pause_max` — pause all focus workers after every N
  requests for a random cooldown (default every 80 requests, 1–3 s)
- `overview_workers` — parallel overview fetchers (default 3);
  each overview request waits a random
  `overview_request_delay_min`–`overview_request_delay_max` (default
  0.5–1.5 s)
- `rulebox_channel_workers` — channels enriched with ruleboxes in
  parallel (default 4); total HTTP concurrency is still capped by the
  shared session pool and request gate (at most `focus_workers`)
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
  authenticator OTP. If the platform's suspicious-login protection forces
  a password reset (Keycloak `UPDATE_PASSWORD`), the dialog switches to a
  **Reset password** panel; enter and confirm the new password to
  continue. Keep **Remember password on this computer** checked to store
  the password encrypted with Windows DPAPI in `config/saved_login.json`
  (the new password replaces the old one after a reset); it is pre-filled
  on the next login. Uncheck it on a successful login to delete the saved
  password.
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
    reports stay in their project subfolders.
  - Each Ruleboxes sheet has one row per applied rulebox: `Rulebox Title`
    holds the card title (ready for filtering) and `Detailed Rulebox`
    combines that title with its `Label: value` parameter lines; there is
    no separate Parameters column.
  - `--refresh` re-fetches cached HTML; rulebox/Twig caches are separate.
    Twig intermediate caches are shared per site, so refresh clears each
    site's intermediate Twig cache at most once per run and later channels
    reuse the fresh templates. Old unversioned Twig caches are ignored and
    rebuilt automatically.

### Tests

The offline unit test suite uses only Python's standard library `unittest` (no network, credentials, or extra dependencies required):

```bash
python -m unittest discover -s tests -t . -v
```

It covers settings/path resolution, credentials and token redaction, HTTP retry and focus pacing, overview fetching/marker validation, 4- and 6-column Twig augmentation and per-site shared Twig caching, rulebox parsing/caching/ordering/tooltip cleaning, exact/broad attribute matching, 4- and 6-column report writing, per-channel Ruleboxes sheets and the cross-channel Ruleboxes summary workbook, Keycloak login form classification and forced password-reset submission, pipeline orchestration, CLI argument wiring, GUI option controls, login reset panel, application/message-box icon wiring (offscreen), and Windows DPAPI saved-password storage. GUI tests set `QT_QPA_PLATFORM=offscreen` automatically; DPAPI tests run on Windows and are skipped elsewhere.

### 😖say good byeeeeee to tedious investigationnnnnnn

### Please remember to run `python -m pip install -r requirements.txt` first.
