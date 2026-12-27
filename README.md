# attrMapGetter

Batch-fetch and parse Productsup dataflow attributes into one Excel workbook per channel.

Pipeline: **select project/site/channel → fetch iframe HTML → parse attributes (plus Twig references) → optionally fetch rulebox details → write per-channel reports (plus an optional cross-channel Ruleboxes summary)**, or one site-level Rule Mapping workbook when **Site Rule Mapping Only** is enabled.

All network access uses plain `requests` (no browser automation or Playwright dependency).

## Documentation map

- [Architecture](docs/architecture.md) — layers and module responsibilities
- [Configuration](docs/configuration.md) — all `config/settings.json` keys and tuning
- [GUI and CLI usage](docs/usage.md) — every control and CLI behavior
- [Rulebox details](docs/rulebox.md) — caching, batch retrieval, sheets
- [Sign-in and session handling](docs/login.md) — Keycloak steps and failure rules

## Quick start

1. Create `config/credentials.json` with your Productsup API token:
   `{"productsup": {"token": "client_id:client_secret"}}`.
2. GUI: `python main.py`, click **Sign in**, then expand a project/site,
   check channels (or a project/site) and press **Start**.
3. CLI: `python main.py --ui cli` (reuses `pu_auth.json` written by the GUI
   Sign in; if missing or rejected, sign in from the GUI first).
4. Version: `python main.py --version` (currently `v0.5.0` from
   `core/version.py`).

## What the GUI does

- **Channel tree**: project → site → channel with lazy loading and two-way
  tri-state checkboxes (partially checked parents show a dash).
- **Filter**: debounced (200 ms) search over loaded nodes only, with a clear
  button and a no-match placeholder. **ACTIVE ONLY** hides inactive channels
  and excludes them from the next run; the count next to the switch shows how
  many are hidden. Checked unloaded projects/sites appear as `+ N unloaded`
  in the selected-channel footer because their channels are fetched when
  Start runs.
- **Options** are grouped into **RUN / RULEBOX / OUTPUT** inside a scroll area
  so the window fits 960×640. The two Rulebox stage switches sit at the same
  level: `Include export-stage ruleboxes (adds Ruleboxes sheet)` (fast) and
  `Include intermediate-stage ruleboxes (slower)` (requires the export stage
  and asks for confirmation).
- **Session/status**: header badge `● Signed in` / `○ Not signed in` /
  `Not connected`; Start stays disabled with a visible reason
  (`Select a channel` / `Run in progress`). Empty-tree and no-match pages
  explain the state instead of showing a blank tree.
- **Log**: level-coloured timestamps and `[INFO]` / `[WARNING]` / `[ERROR]`
  tags, **Copy** / **Clear** actions, `[WARN]` lines mirrored from report
  writing.
- **Cancel / retry** work at every stage (unloaded-node fetch, HTTP, rulebox,
  Twig, report writing); result dialogs list failed channels and offer
  **Retry failed** (same options, cancelled channels not retried) and
  **Open reports folder**.
- **Shortcuts**: `Ctrl+F` focuses the filter, `Ctrl+Enter` starts, `Esc`
  cancels, `Ctrl+L` opens Sign in. Option values, ACTIVE ONLY, Site Rule
  Mapping Only, window geometry and splitter layout are remembered in
  `config/ui_state.ini`; non-default CLI flags override them for that launch.

## Options and CLI flags

| GUI option | CLI equivalent / effect |
| --- | --- |
| **Refresh all caches (HTML + Twig + rulebox)** | `--refresh` bypasses overview HTML, Twig and rulebox caches |
| **Include export-stage ruleboxes** | `--rulebox` adds a `Ruleboxes` sheet to each channel report |
| **Include intermediate-stage ruleboxes** | `--rulebox --rulebox-intermediate` (slower, prints a warning) |
| **Rulebox attrs** + **Exact / Broad** | `--rulebox-attrs a,b` (requires `--rulebox` or `--rulebox-intermediate`) and `--rulebox-attr-match broad` (default exact, case-insensitive) |
| **Site Rule Mapping Only** | GUI only; writes one 7-column site workbook per site and skips per-channel reports and Ruleboxes summaries (`_errors.xlsx` is still written) |
| **Split reports into site subfolders** | `--no-site-folders` (or `report.group_by_site: false`) writes reports under `reports/{project}/` |
| **ACTIVE ONLY** | `--active-only` (also switches the GUI toggle on at launch) |
| **Output dir** | `--out PATH` |
| **Reload config** | GUI only: re-reads `config/settings.json` atomically (blocked while a run or sign-in is in progress) |
| **Caches…** | GUI only: per-category cache sizes and selective clearing (never touches reports) |
| **Remember password on this computer** | Windows DPAPI-encrypted `config/saved_login.json` |

## Outputs

```text
output/
├── html/slimedit_{channel_id}.txt          overview HTML cache
├── cache/                                  Twig / rulebox / list caches
└── reports/
    ├── {project}/{site}/{name}__{timestamp}.xlsx            per-channel report
    ├── {project}/{site}/Rulebox Lists__{timestamp}.xlsx     shared intermediate lists
    ├── Ruleboxes_summary__{timestamp}.xlsx                  cross-channel ruleboxes
    ├── {project}/{site}/{site_name}_ruleboxes_{timestamp}.xlsx  Site Rule Mapping Only
    └── _errors.xlsx                                         failed channels (if any)
```

With `group_by_site: false`, per-channel reports go directly under
`reports/{project}/` and shared list workbooks use
`{site}__Rulebox Lists__{timestamp}.xlsx`.

### Report columns and connections

First-sheet columns:

- 6-column dataflows: `Import | Import Connection | Rule | Intermediate | Export Connection | Export Rule | Export | Data Source`
- 4-column dataflows: `Import | Import Connection | Rule | Intermediate | Data Source`

Connection labels: `Main` (first explicit upstream connection), `Sub` (later
or upstream-only lines), `Warning Connection` (unresolved source or
`[Column not defined]`), `Error Connection` (fetched rulebox focus page
confirmed empty; only when rulebox details are enabled), `Twig Reference`
(synthetic Text Template row) and `—` (no upstream attribute or unavailable).
Styling: `Sub` light blue, Warning amber, Error light red, Twig rows green.
Connection parsing is pure HTML, so it works on saved overview pages too.

### Rulebox details and long lists

- A `Ruleboxes` sheet is added per channel and a cross-channel
  `Ruleboxes_summary` workbook is written when any rulebox is retrieved.
  Main-sheet `Rule` / `Export Rule` cells are replaced by `Detailed Rulebox`
  text when retrieved.
- Long list parameters (`search`, `input`, `search_values` by default; over
  `100` values or `5000` chars) become compact blocks with value/char count,
  `List Ref: L-…`, a `Full list:` location and a 10-value preview; full values
  live in `Rulebox Lists` sheets. Intermediate lists are shared per site in
  `Rulebox Lists__{timestamp}.xlsx`; export lists stay in the feed workbook.
- Cells over Excel's 32,767-character limit are truncated with a
  `⚠ TRUNCATED` first-line warning and highlighted; one `[WARN]` log line per
  affected report or shared `Rulebox Lists` workbook, one for the summary
  when needed, plus a total. Full rulebox behavior and cache details:
  [docs/rulebox.md](docs/rulebox.md).

## Configuration

`config/settings.json` holds all non-style tunables:

| Key | Purpose |
| --- | --- |
| `hosts` | API / dataflow / auth hostnames (default API `https://platform-api.productsup.io`) |
| `endpoints` | URL templates and `login_default_url` |
| `http` | timeouts, worker counts, focus request pacing, retry policy |
| `paths` | auth file, credentials, output, saved login, UI state, stylesheet |
| `login` | `max_steps` |
| `validation` | `page_markers`: required overview HTML markers (`source-columns`, `intermediate-columns`) |
| `report` | file/sheet names, `write_workers`, `group_by_site`, `rulebox_lists` thresholds, timestamp format |

Set `ATTRMAPGETTER_CONFIG` to load an alternate settings file. Relative paths
resolve against the project root, not the current directory. Full tuning
reference: [docs/configuration.md](docs/configuration.md).

## Sign-in and session handling

- Click **Sign in** → email + password → authenticator OTP (Enter submits the
  active step); a forced Keycloak password reset switches to a **Reset
  password** panel.
- Verification runs on the dataflow root (`endpoints.login_default_url`,
  default `https://dataflow.productsup.com/`), independent of any selected
  channel. Landing on a non-auth ProductsUp page (HTTP < 500, not the Keycloak
  form) with a `PHPSESSID` cookie is required to save the session; Keycloak
  cookies alone are rejected. Landing 401/403/404 with `PHPSESSID` still saves
  the session with a warning.
- Saved cookie `expires` values never block Start or show warnings. When a run
  actually hits a 401/403/unauthorized response or login-redirect warning,
  the GUI asks **Sign in again now?** at the end of the run; the CLI prints no
  session-cookie notice.
- Details and exact messages: [docs/login.md](docs/login.md).

## Tests

```bash
python -m unittest discover -s tests -t . -v
```

Offline standard-library `unittest` suite (no network or credentials); GUI
tests use `QT_QPA_PLATFORM=offscreen`. CI runs on Ubuntu and Windows with
Python 3.13 (`.github/workflows/tests.yml`); Windows also covers DPAPI
saved-password tests.

### 😖say good byeeeeee to tedious investigationnnnnnn

### Please remember to run `python -m pip install -r requirements.txt` first.
