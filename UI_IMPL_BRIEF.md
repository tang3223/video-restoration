# UI implementation brief (approved design)

`frontend/design/DESIGN.md` + `frontend/design/mockup.html` are APPROVED by the user. Implement them.
`API.md` is the contract. `PROJECT_SPEC.md`/`AGENTS.md` rules still apply (fixtures only, no real media names).

Decisions taken by the owner (do not re-open):
1. Jellyfin lookup: YES, read-only backend enrichment + same-origin poster proxy, configured path map.
2. Progress: stage-only stepper. Do NOT invent percent/fps/ETA.
3. "Apply suggested" stays a client-side hint; server `recommendation` is always `review` and is shown verbatim.
4. Batch status: per-job polling only. No new batch endpoint.
5. `both` stays visible-but-disabled when absent from `capabilities.operations`.

## Phase A — backend Jellyfin enrichment (this task)

New module `videosvc/jellyfin.py`:
- stdlib only (`urllib.request`); NO new dependency (production deps are fastapi/uvicorn/psycopg only).
- Config env (add to `videosvc/config.py` Config, validated like the others, all optional):
  - `VS_JELLYFIN_URL` (e.g. `http://192.0.2.11:8096`), `VS_JELLYFIN_API_KEY` (secret; never log, never return to clients).
  - `VS_JELLYFIN_PATH_MAP`: JSON array `[{"jf_prefix": "/volume1/video", "root_id": "video", "prefix": "2024"}]` meaning a Jellyfin-side path prefix maps to `<root_id>` + relative `<prefix>`. Unmapped paths get NO match — never guess.
  - `VS_JELLYFIN_TIMEOUT` (default 10 s).
- Behaviour: one in-memory catalog cached with a TTL (default 600 s), built by paging `GET /Items?IncludeItemTypes=Movie&Recursive=true&Fields=Path,ProductionYear` with `api_key`. Build a dict `jf_path -> (item_id, name, production_year)` once; all lookups are dict hits. Server-side `Path=` filtering is unsupported (verified), so never filter remotely.
- Public API: `client.meta_for(root_id, rel_path) -> {"title","year","poster_url"} | None` and `client.fetch_poster(item_id) -> (bytes, content_type) | None`. Any network/parse failure returns None and records a reason for `capabilities`, never raises into a request (except poster proxy, which returns 502).
- Failure is never fatal: unset/invalid config ⇒ feature disabled, `available: false` with `reason`.

API additions (all additive; existing tests must keep passing):
- `GET /capabilities` gains `jellyfin: {available, reason}`.
- `GET /scans/{id}` items gain a `jellyfin` key: `{"title","year","poster_url"} | null`. Look up on serialization; nothing is stored in the DB, and a Jellyfin failure must not fail the response.
- `GET /jellyfin/poster/{item_id}` → the image bytes, `Cache-Control: public, max-age=86400`. `item_id` must match `^[A-Za-z0-9]{1,64}$`. Never proxy the API key to the browser, never accept a full URL from the client.
- Must keep working with Jellyfin unconfigured (the normal case in tests and on the container).

Tests (`tests/test_jellyfin.py`), NO network — inject a fake fetch function:
- Unconfigured ⇒ `available: false`, scan items carry `jellyfin: null`, poster route 404.
- Mapping: mapped path matches, unmapped path returns None, prefix boundary correct (`/volume1/videoX` must not match `/volume1/video`), case/backslash tolerance per config only.
- Cache: second lookup does not fetch again; TTL expiry refetches.
- Upstream error / bad JSON ⇒ None + `available` reports the reason; `/scans/{id}` still 200.
- Poster: valid id proxies bytes with the cache header; regex-invalid id 422/404; upstream failure 502; the API key never appears in any response body.
- Existing suite stays green.

Do not touch the frontend in phase A. Report: files changed, new env vars, test count.

## Phase B — frontend app (Vue 3 + Vite)

Implement `frontend/design/DESIGN.md` faithfully. This is the approved design; do not redesign it.
Location `frontend/app/`; package.json deps: `vue`, `vite`, `@vitejs/plugin-vue` only — no router, no Pinia, no CSS framework, no icon lib, no external fonts/CDNs.

- `vite.config.js`: `base: '/'`, `build.outDir: '../videosvc/static'`, `emptyOutDir: true`; dev proxy maps `/health`, `/capabilities`, `/scans`, `/batches`, `/jobs`, `/jellyfin` to `http://127.0.0.1:8000`.
- Serve the built SPA from FastAPI: in `create_app`, LAST (after every route), if `videosvc/static/index.html` exists, `app.mount('/', StaticFiles(directory=..., html=True))`. It must not shadow the API routes, and its absence must not break anything (tests, Docker).
- Components map 1:1 to the four sections: `ChooseWork`, `ReportSelect`, `Progress`, `FinalReport`, plus a small reactive store module (`src/store.js`) holding capabilities/scan/selection/jobs and the polling loops. No state library.
- Copy the palette/typography/spacing from the mockup. All API calls relative (same origin).
- Behaviour that matters: capability gating and `disabled_operations` reasons; scan poll until terminal with an escape hatch on failure/interrupted; the report table with select-all + indeterminate, disjoint filter chips and overlapping filters, per-row action select, bulk "Set selected to", "Apply suggested" as a labelled client hint that requires an explicit click; confirm posts `confirmed: true` and every selected item including `skip` rows; `409` shows the stale banner with "Re-scan folder" and "Exclude stale & retry" (re-post without the offending items); per-job polling stops on terminal status and cleans up on unmount; stage-only stepper (no invented percent/fps/ETA); `interrupted` explained, no cancel control; final report computed client-side and shown only when every job is terminal; Jellyfin poster/title/year with filename + "no match" fallback, poster URL from `jellyfin.poster_url`, `onerror` falls back to the placeholder.
- Accessibility per DESIGN.md: labelled controls, `aria-pressed` chips, `role=alert` banners, `aria-live` selection count, `role=progressbar` steppers, `:focus-visible` ring, ≥44px targets, no colour-only state.
- No fabricated data anywhere: if the API does not return it, the UI does not show it.

Verification you must complete before reporting: `npm install`, `npm run build` (must succeed, no warnings that imply broken assets), and `python -m pytest tests -q` still green. You do NOT need to write frontend unit tests; say so explicitly in the report.
Do not modify videosvc business logic beyond the static mount. Update API.md + HANDOFF.md with the build/serve/dev commands.
