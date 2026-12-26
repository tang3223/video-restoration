# Video Service

Phase 1 runs natively on HPPC under systemd. Mini server is development/test only. Docker app + Terraform are Phase 2; the dedicated PostgreSQL container stays on HPPC.

Local-only HTTP API + worker + PostgreSQL queue. Dependencies and runtime use `uv` with committed `uv.lock`. HPPC native runtime uses the shared broker for `upscale` and `restore`; `both` is one broker job (wrapper `video-both`).

## Run
```
uv sync --locked                                 # creates .venv from uv.lock, incl. dev/test group
export VS_DATABASE_URL=postgresql://USER:PASSWORD@127.0.0.1:5432/DBNAME   # existing PostgreSQL DB; migrations run at startup
export VS_ROOTS='{"media":"/mnt/nas"}'           # HPPC rw mount; app protects source and publishes new files
export VS_WORK_DIR=/path/to/work                 # per-job outputs; must not overlap any root
uv run --locked python -m videosvc             # binds 127.0.0.1:8080 (VS_HOST / VS_PORT to change)
```
HPPC uses the explicitly approved existing rw NFS mount. The application publishes only verified new outputs beside the source, atomically without clobbering; originals are never written. Only successful restoration adds `-U`; upscale/web outputs use the original stem with `.mp4`.
Run exactly one process per database: startup marks any `running` job `interrupted` (not retried).

## Test
```
export VS_TEST_DATABASE_URL=postgresql://USER:PASSWORD@127.0.0.1:5432/DBNAME  # needs CREATE SCHEMA; each test uses and drops its own schema
uv run --locked pytest
```
Without the variable, DB tests skip; path-safety tests still run.

## API (implemented)
- `GET /health` → `{"status":"ok"}` (checks DB)
- `GET /capabilities` → adapter, roots, operations (real+HPPC: restore and upscale only), disabled_operations
- `POST /jobs` `{"root_id","path"(relative),"operation":"upscale|restore|both"}` → `201 {"id","status"}`; `422` for unknown root, traversal/absolute path, symlink escape, non-file, non-video extension
- `GET /jobs/{id}` → `status` (queued/running/succeeded/failed/interrupted), `stage`, `error`, `output_path`

- `POST /scans`, `GET /scans/{id}`, `POST /batches`: folder scan (32 midpoint frames, injected detector; the production Kukkiri backend is absent, so findings are `inconclusive`) and explicitly confirmed batches. Scans never start processing. Details in `API.md`.

## Kukkiri detector (off by default)
Scans report `inconclusive` unless the detector is opted in with **both** `VS_KUKKIRI_ENABLED=true` and `VS_GPU_SESSION_ACTIVE=true`
(enabled without the gate refuses to start). `VS_GPU_SESSION_ACTIVE` is an assertion, **not proof**: the host wrapper must first take the
shared GPU lock and stop Qwen (and recover it afterwards); this app never touches systemctl or the GPU lock. Also set `VS_KUKKIRI_IMPORTS`
(JSON symbol → module map, see `API.md`) and run the service with the Kukkiri venv's Python (it must import those modules and `cv2`). The
model loads lazily in the scan worker, never at API startup, and unit tests use fake modules only. Untested on real hardware.

Hardware probing in `/capabilities` arrives in later phases.

## License
GPL-3.0-only — see `LICENSE`. Vendored `vendor/kukkiri` is GPL-3.0-only with the NVIDIA libraries exception; third-party dependencies and their licenses are listed in `THIRD_PARTY_NOTICES.md`.
