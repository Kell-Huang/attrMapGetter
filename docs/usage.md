# GUI and CLI usage

Sign-in verification details live in [login.md](login.md); rulebox behaviour lives in [rulebox.md](rulebox.md); configuration keys are documented in [configuration.md](configuration.md).

## GUI

Run `python main.py`. **Cancel** is honoured at every stage: while
channels of unloaded tree nodes are being fetched (the pipeline does
not start), during the HTTP / rulebox / Twig stages, and while reports
are written (in-flight feeds finish, feeds not started are skipped and
shown as `cancelled`; the progress label shows done/total channels (or
feeds/requests during rulebox) and the status capsule shows the active
stage, `Rulebox` or `Cancelling…`). Cancelled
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
count next to the ACTIVE ONLY switch shows how many inactive channels
are hidden (the footer hint stays fixed); the setting is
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
ruleboxes even when "Include intermediate-stage ruleboxes" is
unchecked; when "Include export-stage ruleboxes" itself is off every
rules cell is `/`.
Long lists are stored once per site in a wide `Rulebox Lists` sheet: one
`List Ref L-...` column per unique ref with its values below, and
`Full list:` points at the sheet and column. Values beyond one column
continue in an extra column for the same ref (`List Ref L-... (2)` on
the same sheet); a new `Rulebox Lists (2)` sheet starts only when a sheet
reaches Excel's 16,384-column limit. Same-feed rows merge column A and
the sheet uses the reference styling (orange/green headers, red no-rule
feeds, wrapped centered rules, no borders, autofilter). Per-channel
reports, `Ruleboxes`, `Ruleboxes_summary` and shared list workbooks are
skipped in this mode; `_errors.xlsx` is still written.
The last Options card
values (out dir, refresh, split by site, rulebox switches/attrs/match,
Site Rule Mapping Only, ACTIVE ONLY) and the window/splitter layout are
saved to `config/ui_state.ini` on
close and restored on the next launch; non-default CLI flags (such as
`--out`, `--refresh`, `--rulebox`) override the remembered values for
that launch. **Caches…** opens the Cache manager: it lists the
Overview HTML, Twig and Rulebox cache categories under the current
Output dir with file counts and sizes (plus a total), can open the
output folder, and clears the selected categories after a confirmation
that spells out what will be deleted; reports are never touched and
the Clear button is disabled while a pipeline or channel fetch is
running (and clearing the rulebox cache also drops the in-process
empty-result and list-name caches; list names are fetched once per
site from `POST /action/get-columns` and never expire). **Reload config**
re-reads `config/settings.json` at runtime (see [Configuration](configuration.md)).

## CLI menu

Run `python main.py --ui cli`. It reuses `pu_auth.json`
written by the GUI login; if it is missing or the server rejects it,
click **Sign in** in the GUI first. Add `--active-only` to list and select active channels
only (inactive channels are filtered out of each site's list; a site
with none prints `No active channels in this site.`); with the GUI the
same flag switches the **ACTIVE ONLY** tree toggle on for that launch.
Its final summary reports cancelled channels separately (`Done: S
succeeded, C cancelled, F failed.`), and it exits with `0` only when
nothing failed or was cancelled.
