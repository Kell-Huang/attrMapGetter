# Rulebox details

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
- In the regular per-channel mode, when at least one rulebox is
  retrieved, a cross-channel `Ruleboxes_summary__{timestamp}.xlsx` is
  also written to the root of `output/reports` (Site Rule Mapping Only
  skips it). It has one `Ruleboxes` sheet (one row per rulebox)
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
  Main-sheet detail cells that combine several ruleboxes put their
  numbered titles in the warning line (`Ruleboxes in this cell: 1.… |
  2.…`), so a huge first entry cannot hide later titles; if the title
  list exceeds the header budget it ends with
  `| ... (+N more; see Ruleboxes sheet)`. The separate `Rulebox Title`
  columns on the `Ruleboxes` and summary sheets are not clipped in
  practice. Report writing logs one `[WARN]` line per affected channel
  report and per affected shared `Rulebox Lists` workbook, one for the
  summary workbook when needed, and a total line (printed by the CLI and
  forwarded to the GUI log panel); Site Rule Mapping Only logs per-site
  workbook warnings and its own total. The omitted text itself is not
  stored in the workbook.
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
  GUI progress shows `done / total feeds · done / total requests`
  (singular `feed` / `request` when the total is 1) with status capsule
  `Rulebox`; the CLI prints throttled
  `[rulebox] done/total requests (done/total feeds)` lines every 10% of
  requests, plus rulebox log lines mirrored to the GUI log.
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
