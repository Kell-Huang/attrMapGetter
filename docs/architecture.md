# Architecture

## Layered design

```text
┌──────────────────────────────────────────────────────────────────────┐
│ UI LAYER (the only place allowed to print / input / touch Qt)        │
│                                                                      │
│ ui/gui.py                         PySide6 entry point (run)          │
│   - loads style.qss, opens the main window, starts the Qt loop       │
│   - re-exports legacy ui.gui names for compatibility                 │
│                                                                      │
│ ui/main_window.py                 AttrMapGetterWindow + _ApiWorker   │
│   - QTreeWidget (project → site → channel), empty/no-match pages     │
│   - tri-state cascade (visible indeterminate state), lazy load,      │
│     debounced search with clear button (loaded nodes only)           │
│   - Sign in button + session badge (● Signed in / ○ Not signed in /  │
│     Not connected)                                                   │
│   - Sign-in worker/dialog wiring and "Signed in" summary dialog      │
│   - Options card in three groups (RUN / RULEBOX / OUTPUT) inside a   │
│     scroll area so small screens fit; Refresh all caches, Include    │
│     export-stage and intermediate-stage ruleboxes + attrs at one     │
│     level + Exact/Broad mode, Site Rule Mapping Only, out dir,       │
│     subfolder switch, Reload config / Caches… buttons                │
│   - Channels footer shows selected count (respects ACTIVE ONLY);     │
│     ACTIVE ONLY stats sit next to the switch                         │
│   - Log card with level highlighting and Copy / Clear actions        │
│   - Progress bar + status capsule (stage, Done · duration, failed)   │
│   - Persistent Start-disabled reason next to Start                   │
│   - Shortcuts: Ctrl+F search, Ctrl+Enter start, Esc cancel, Ctrl+L   │
│   - Cancel at every stage (unloaded-node fetch, pipeline, writing)   │
│   - App icon on main window, login dialog and message boxes          │
│   - Re-login prompt only after real 401/403/login redirect           │
│   - Result dialogs: failed list + Retry failed / Open reports folder │
│                                                                      │
│ ui/login.py                       LoginWorker(QThread) / LoginDialog │
│   - drives core.login.LoginFlow off the GUI thread; multi-step       │
│     email/password/OTP/select/password-reset panels                  │
│   - "Remember password" checkbox; saves/clears DPAPI-encrypted       │
│     credentials in config/saved_login.json                           │
│                                                                      │
│ ui/preferences.py                 QSettings-backed GUI state         │
│   - saved Options card values, window geometry and splitter state    │
│                                                                      │
│ ui/cache_dialog.py                Cache manager dialog               │
│   - per-category file count/size; clears selected caches (busy guard)│
│                                                                      │
│ ui/widgets.py                     Reusable widgets                   │
│   - card/button factories, self-painted header band and login rail   │
│     (colours and numeral font from style.qss qproperty-* rules),     │
│     _ElidedLabel (header copy) and _LogHighlighter (log palette)     │
│                                                                      │
│ ui/theme.py                       App metadata & shared helpers      │
│   - app constants/version, icon, message boxes, tracking helper      │
│   - style.qss loader; plural/progress/elapsed/style-property         │
│     helpers                                                          │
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
│   - verifies required page markers (export section is optional)      │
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
│   - retries transport errors and configured statuses with backoff    │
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
│   - returns rows, has_export and a ConnectionMap                     │
│                                                                      │
│ core/connections.py               Explicit connection parsing        │
│   - connection-input / connection-output lists from overview HTML    │
│   - Main / Sub / Warning / Error edges for report columns            │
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
│ pu_auth.json                     cookies from the GUI Sign in button │
└──────────────────────────────────────────────────────────────────────┘
```

## Directory structure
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
│   ├── connections.py        Explicit connection parsing (Main/Sub/Warning)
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
│   ├── login.py              LoginWorker + multi-step LoginDialog
│   ├── widgets.py            Card/button factories, elided label, log highlighter
│   ├── theme.py              App constants, icons, message boxes, QSS loader, helpers
│   ├── cli.py                Terminal menu
│   └── icons/
│       ├── app.ico           Multi-size app/window/message-box icon
│       ├── app.png           App icon PNG fallback (512px)
│       ├── arrow_down.svg
│       ├── arrow_right.svg
│       ├── check.svg
│       ├── check_light.svg
│       ├── dash.svg          Tree indeterminate checkbox dash
│       ├── dash_muted.svg    Disabled indeterminate checkbox dash
│       ├── lamp_off.svg      ACTIVE ONLY off icon
│       ├── lamp_on.svg       ACTIVE ONLY on icon
│       ├── sliders.svg
│       ├── terminal.svg
│       └── tree.svg
│
├── main.py                   Entry point
├── CHANGELOG.md              Release history (Keep a Changelog style)
├── docs/                     Detailed documentation
│   ├── architecture.md       Layers, module map and directory tree
│   ├── configuration.md      settings.json keys and tuning
│   ├── login.md              Sign-in flow and session handling
│   ├── rulebox.md            Rulebox retrieval, caches and sheets
│   └── usage.md              GUI and CLI behavior
├── .github/
│   └── workflows/
│       └── tests.yml         CI: unittest on Ubuntu + Windows (Python 3.13)
├── style.qss                 Unified stylesheet: main window and login dialog
│                             share one warm-paper / ink / burnt-orange theme,
│                             with qproperty palettes for self-painted widgets
│                             (login brand rail, main header band, step ticks);
│                             log highlighter colours live in ui/widgets.py
│                             because QSyntaxHighlighter formats are not QSS
├── requirements.txt          requests / openpyxl / PySide6
├── Pipfile / Pipfile.lock
├── tests/                    Offline unittest suite (stdlib, no extra deps)
│
├── config/
│   ├── settings.json         Hosts, endpoints, HTTP tuning, paths, report names
│   ├── credentials.example.json Example credentials file
│   ├── credentials.json      API token only (gitignored)
│   └── saved_login.json      DPAPI-encrypted saved password (gitignored)
├── pu_auth.json              Created by the GUI Sign in button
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
