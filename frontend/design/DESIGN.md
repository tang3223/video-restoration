# UI design (review only — no Vue/app code before approval)

Artifact: `mockup.html` (one static file, dark theme, no external fonts/CDNs/frameworks; a ~5-line inline script only previews select-all/indeterminate). All media names/titles in it are invented fixtures. Requirement refs are to `PROJECT_SPEC.md`; endpoints are the real contract in `API.md`.

## Flow and screens

One page, four stacked sections (desktop) / same order (mobile).

| # | Screen | Content | Endpoint |
|---|---|---|---|
| 0 | Header | API/adapter/detector pills from capabilities; Jellyfin pill | `GET /health`, `GET /capabilities` |
| 1 | Choose work | Mode toggle: **Scan folder** (root select + relative folder) or **Single file** (root, file, operation) | `POST /scans {root_id,path}`; `POST /jobs {root_id,path,operation}` → `201 {id,status}` |
| 2 | Report + selection | Counts, filters, per-row action, bulk set, select-all, confirm | `GET /scans/{id}` (poll while queued/running), `POST /batches` |
| 3 | Progress | One card per job, stage stepper, outcome/error | `GET /jobs/{id}` per `job_ids` |
| 4 | Final report | Counts + per-file table | derived from step 3 results |

### States
- **Scan**: idle → `queued/running` (poll, spinner text) → `completed` (go to report). `failed` (limit exceeded, `error` shown, batch disabled), `interrupted` (offer new scan; no retry). `422` shown inline on the path field (traversal, absolute, symlink, not a directory). Detector `available:false` → banner with `reason`; all rows will be `inconclusive`.
- **Report**: filters (All, Mosaic, Below 1080p, Inconclusive, Prior positive) are client-side over `items[]`. Bulk: “Apply suggested” (client R3 hint: detected & <1080p → restore then upscale; low-res negative → upscale only if user asks; unknown/conflict → leave on review) and “Set selected to …”. Row action select: `both | restore | upscale | web | skip`. Operations absent from `capabilities.operations` render disabled with the `disabled_operations` reason (today `both` on HPPC). Header checkbox selects all selectable rows and is indeterminate when partial; on mobile a “Select all” bar replaces the hidden header.
- **Recommendation**: server `recommendation` is always `review` with `reasons[]` — display that verbatim; the “suggest …” text is a labelled client hint, never auto-applied.
- **Confirm**: button states exact counts (“5 jobs · 1 skipped”); sends `confirmed: true` plus every selected row (skip rows are sent as `skip`; they create no job). Sticky at the bottom on mobile.
- **Stale (409)**: the API has no pre-check, so staleness appears only after `POST /batches` returns `409 {stale_or_invalid:[{item_id,reason}]}`. The whole batch was rejected. A warning banner **directly above the confirm bar** lists affected files; affected rows turn red with “stale since scan” and their action is disabled. Buttons: **Re-scan folder** or **Exclude stale & retry** (re-POST without those items). `409` for a non-completed scan and `422` for duplicate/foreign items use the same banner pattern.
- **Progress**: job `status` queued / running / succeeded / failed / interrupted + `stage` (`probe … publish`). The API has **no percent, fps or ETA** (earlier mockup showed them; removed) → segmented stage stepper, not a numeric bar. Failed jobs show `outcome` + `error` in text (e.g. `video_reencode_required`, `output_conflict`, `restore_skipped`, `stale_source`). No cancel control (not in API). Skipped rows are not jobs. Job→row mapping uses `root_id`+`rel_path` on the job, since `POST /batches` returns only `job_ids`.
- **Final report**: shown when every job is terminal. Counts (succeeded, failed, no-job, restored with `-U`, web remux, stale excluded) and elapsed time are computed client-side; table shows `outcome`, `published_path`, `error`. Not shown (no data): source hash before/after, stage timings, fps. Export is optional and client-side only.

## Ordering rules (fixed slips)
Same row order everywhere (table → progress → final): fixture-a, b, c, d, g. Counts reconcile: 7 scanned; 6 selected (1 skip, no job) = 5 jobs; 1 stale excluded; final 3 ok + 2 failed.

## Layouts
- **Desktop (>760px)**: max-width 1180px; table columns checkbox · file (poster, id, title/year) · resolution · finding · recommendation · action. Toolbar sits above the table; the warning banner then confirm bar below it.
- **Mobile (≤760px)**: table becomes per-row cards (grid: checkbox · file · resolution; then finding, recommendation, full-width **action dropdown**). Header hidden; “Select all” bar above rows. Single-column forms; confirm bar sticky bottom, buttons full width; stats 2-up. No horizontal page scroll.

## Jellyfin metadata (proposed, not in `API.md`)
Show poster (2:3), title, year per row under the filename; fall back to filename + “No Jellyfin match” and a “?” poster. **No Jellyfin endpoint exists**, and the spec doesn’t yet approve one, so this needs a spec/API decision first: a backend lookup (e.g. keyed by `scan_id`/`item_id`) that returns title/year/poster and proxies poster images same-origin (no browser calls to Jellyfin, no external hosts). **Path mapping**: Jellyfin reports its own library paths; the backend must map `Jellyfin library prefix ↔ root_id + rel_path` through configuration (like `VS_PUBLISH_ROOTS`), matching on the mapped path; unmapped or ambiguous matches show “No match”, never a guess. Metadata is display-only and never affects the action or any path sent to the API.

## Accessibility
- Contrast: body text `#e6edf3` on `#161b22` (≈14:1); secondary `#a2afbc` (≈7:1); tag text on tinted backgrounds ≥4.5:1; minimum text 12px. State is never color-only (text labels + ⚠ glyph).
- Focus: `:focus-visible` 2px `#ffd479` outline with offset on all controls; native controls keep keyboard behavior.
- Targets: every control ≥44×44px (buttons, chips, selects, inputs, and checkboxes via 44px label hit-areas), including mobile.
- Semantics: labelled inputs/selects (per-row `aria-label`), filter chips use `aria-pressed`, stale banner `role=alert`, selection count `aria-live=polite`, stage stepper `role=progressbar` with value text, `prefers-reduced-motion` honored.

## Open points for the reviewer
1. Approve adding a Jellyfin lookup + path-mapping config to the backend (or drop poster/title).
2. Accept stage-only progress, or add progress fields to `GET /jobs/{id}`.
3. Should the client offer “Apply suggested” (R3 hints) given the server always returns `review`?
4. Add a batch-level status endpoint, or keep client polling per job?
5. `both` is disabled on HPPC today; the UI keeps it visible-but-disabled.

## Changelog
1. Select-all checkbox (`#all`) now has an accent outline, a visible "Select all" label and a title; the inline script sets it indeterminate (6 of 7).
2. Chips fixed: detected 3 · not detected 2 · inconclusive 1 · stale 1 = 7 (disjoint); Below 1080p 3 and Prior positive 1 are dashed, separately labelled overlapping filters.
3. Stale row (fixture-f.mp4) action cell is a disabled "Re-scan" button with a reason title.
4. Section 1 row tightened: root select, 160px folder input, Scan directly after; free space at the right.
5. Job-result chips (section 3 badges, section 4 result column) are outlined/neutral; saturated red/green is reserved for file detection findings.
