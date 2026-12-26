# API contract (implemented)

Local-only HTTP, JSON. Phase 2 adds the `web` operation; phase 3 adds scans and batches (below).

- `GET /health`, `GET /capabilities` (`operations` now includes `web`; `web_video_reencode` is `false`).
- `POST /jobs` `{"root_id", "path", "operation": "upscale|restore|both|web"}` → `201 {id, status}`; `422` for bad root/path/operation.
- `GET /jobs/{id}` → `id, root_id, rel_path, operation, status, stage, error, output_path, published_path, outcome, created_at, updated_at`.

## NAS publication (R6; `videosvc/publish.py`, migration `004_published_path.sql`)

Off by default (outputs stay in `<work_dir>/jobs/<id>/`). Set `VS_PUBLISH_ROOTS` to a JSON map `{root_id: directory}`: a
**write view** of the same share for each source root id. It must exist and either equal the read root (the single
user-approved rw mount; the writable-root guard is waived only for that case, and originals are protected by no-clobber
publication and the source-name check) or be disjoint from it; partial overlaps and overlap with `work_dir` are refused. A root id without an entry is
never published. Only the publisher writes to this view.

After a job that really wrote a deliverable (a non-fake adapter's output, or a `web` `remux`/`audio_aac` result) succeeds
locally, stage `nas_publish`:
1. The destination directory is the source's directory (from the re-validated `rel_path`, never a client path). It must
   already exist; it is not created.
2. Directories are walked by descriptor, each opened with `O_NOFOLLOW|O_DIRECTORY`; any symlink (also the root, the
   source file, or one swapped in mid-run) fails the job.
3. The local output is copied to a hidden `.<name>.<uuid>.tmp`, fsynced, re-read and SHA-256/size-verified against the source.
4. It is hard-linked to the final name (fails if the name exists: no clobber, no partial final file), then the temp is removed.
   A filesystem without hard links fails closed.

Published names: only successful restoration (`restore`/`both`) adds `-U` → `<stem>-U.mp4`; `upscale` and `web` keep the
input stem with no added suffix and an `.mp4` extension (`<stem>.mp4`; `a.mkv` → `a.mp4`). An existing destination, or a
name equal to the source's own name (e.g. `a.mp4` → `a.mp4`), fails with `output_conflict` before processing starts, even if
the write view is misconfigured and the original is absent there. Nothing is overwritten.
`VS_PUBLISH_REQUIRED=true` (default false; `GET /capabilities` shows `publish.required`/`publish.roots`): a job for a root id
without a publish view that would produce a real deliverable fails with outcome `publish_not_configured` (upscale/restore before
any processing; `web` once a file was produced) instead of succeeding with the output only in `work_dir`.
Not published: fake-mode jobs, `web` `skip` (no output), and failed jobs. Failure outcomes: `output_conflict`,
`publish_failed`, `verify_failed`; the job is `failed`, the local output stays in `work_dir`, nothing at the final name changes.
On success `GET /jobs/{id}` has `published_path` (the path in the publish view); `output_path` remains the local file.

## `web` operation (R4)

The worker probes the source with `ffprobe` (local files only, `-protocol_whitelist file`, per-call timeouts) and classifies it:

| `outcome` | Meaning | Job result |
|---|---|---|
| `skip` | MP4, H.264 `yuv420p`, AAC (or no audio), `mov_text`-only subtitles, `moov` before `mdat` | `succeeded`, `output_path` null, nothing written |
| `remux` | compatible streams, but non-MP4 container or missing Fast Start | `succeeded`, `-c copy -movflags +faststart`; output `<stem>.mp4` |
| `audio_aac` | compatible video, non-AAC audio | `succeeded`, video and existing AAC tracks copied; incompatible audio → AAC; output `<stem>.mp4` |
| `video_reencode_required` | video is not 8-bit H.264 `yuv420p` | `failed`, `error` says NVENC is not wired; **no CPU fallback**, no output |
| `unsupported_track` | any stream other than video/audio/`mov_text` (data, attachments, cover art, other subtitles) or no video | `failed`; tracks are never dropped |
| `unsupported_container`, `tool_error`, `timeout`, `verify_failed`, `output_conflict` | other failures | `failed` with `error` |

Stages: `probe → convert → verify → publish`. Output is built as a hidden partial file in `<work_dir>/jobs/<id>/`, verified
(duration within max(0.5 s, 1 %), same track types/count, H.264 `yuv420p` and unchanged resolution, AAC audio, `ftyp` first
and `moov` before `mdat`), then published by hard link, which fails instead of overwriting. The partial is always removed.
Output is named `<stem>.mp4` (no `-U`; that is for restoration only). The source is never modified.

New config env: `VS_FFMPEG`, `VS_FFPROBE` (default on PATH), `VS_PROBE_TIMEOUT` (30 s), `VS_CONVERT_TIMEOUT` (3600 s).
Migration `002_web_operation.sql` adds the `web` operation and `jobs.outcome`.

## Scans and batches (phase 3)

Scans never enqueue or run processing. `GET /capabilities` gains `scan`: `detector {name, available, reason}`, `samples` (32),
`frame_decode` (`cpu`), `limits {files, entries, depth}`. `detector.available` is `false` by default with `reason`
`disabled: VS_KUKKIRI_ENABLED is not true`. With the detector enabled (see below) it stays `false` (`reason` "not initialized; starts
lazily on the first scan") until the scan worker has initialized the model successfully, and reports `init failed: ...` if init
failed. The API never initializes the model, so `/capabilities` before the first scan is not proof the GPU path works.

### Kukkiri detector configuration

- `VS_KUKKIRI_ENABLED` (`true|false`, default `false`) and `VS_GPU_SESSION_ACTIVE` (`true|false`, default `false`). Other values are
  rejected. Enabled without `VS_GPU_SESSION_ACTIVE=true` refuses to start. The env var is only a deployment assertion, not proof: the host
  wrapper must hold the shared GPU lock and have Qwen stopped before starting the service; the app does no `systemctl`/GPU control.
- `VS_KUKKIRI_IMPORTS`: JSON object mapping each of `gate, CensorDetector, RFDETRSize, detector_checkpoint, detector_size, default_dir,
  pick` to the module that provides it (taken from the HPPC helper's imports); required when enabled.
- Disabled: nothing is decoded and every item is `inconclusive`. Enabled: the model is created lazily on the first non-empty scan, reused
  across videos; each extracted PNG is read to BGR (`cv2.imread`) and sent to `detect_frames_fast([frame], batch_size=1)`; any label
  `gate.LABEL_MOSAIC` is a positive. Init, decode, inference or result-shape errors are recorded and make the item `inconclusive`.

- `POST /scans` `{"root_id", "path": ""}` (directory relative to the root, `""` = root) → `201 {id, status}`; `422` for unknown root,
  traversal, absolute path, a symlinked directory component, or a non-directory.
- `GET /scans/{id}` → `id, root_id, rel_path, status (queued|running|completed|failed|interrupted), error, counts
  {files, detected, not_detected, inconclusive, with_errors}, created_at, updated_at, items[]`; `404` if unknown.
  Item: `id, rel_path` (root-relative), `status (pending|done)`, `finding (detected|not_detected|inconclusive)`,
  `identity {size, mtime_ns, inode, sample_hash}` (hash of size + first/middle/last 1 MiB), `duration`, `meta` (container, video
  codec/size/pix_fmt, audio and subtitle codecs, `web` = phase 2 classification or failure reason), `frames_decoded`,
  `frames_positive`, `error`, `prior_positive`, `recommendation`, `reasons`.
- Inventory is recursive, skips every symlink (files and directories), keeps only video suffixes, and is bounded by `VS_SCAN_MAX_FILES`
  (2000), `VS_SCAN_MAX_ENTRIES` (50000), `VS_SCAN_MAX_DEPTH` (12). Exceeding a limit sets the scan `failed` (no silent truncation);
  a failed scan cannot back a batch. `VS_FRAME_TIMEOUT` (60 s) bounds each frame extraction.
- Sampling: exactly 32 timestamps `duration*(j+0.5)/32`, one single-threaded CPU `ffmpeg` frame at a time. `detected` = any positive
  frame; `not_detected` = all 32 decoded, no error, no hit; anything else (including 31/32, probe failure, detector error) is
  `inconclusive`. With no available detector, nothing is decoded: every item is `inconclusive`, `frames_decoded` 0, `error` says so.
- `prior_positive`: an earlier scan marked the same root+path, or the same `sample_hash`, `detected`. Positive-then-negative stays
  visible in `reasons` for review.
- `recommendation` is always `review`: resolution/upscale thresholds are undecided (spec), so none is guessed; `reasons` explain why.
- `POST /batches` `{"scan_id", "confirmed": true, "selections": [{"item_id", "action": "skip|web|upscale|restore|both"}]}`
  → `201 {batch_id, job_ids, skipped}`. `confirmed` must be the JSON boolean `true` (else `422`). In one transaction, before any
  insert: scan must be `completed` (`409`), items must belong to the scan and not repeat (`422`), and each non-skip item's current
  identity must equal the scanned one (`409 {detail: {stale_or_invalid: [{item_id, reason}]}}`); any problem rejects the whole batch.
  Only non-skip selections become jobs; unselected items get none. The worker rechecks identity before running; a changed source fails the
  job with `outcome: stale_source`.

Migration `003_scans_batches.sql` extends `scans`, `scan_items`, `batches` (`selections`) and `jobs` (`source_identity`). Startup
marks `running` scans `interrupted` (never retried).

## Jellyfin enrichment (read-only; `videosvc/jellyfin.py`, stdlib `urllib` only)

Optional; unset = disabled (the normal case). All three of the first group must be set together or startup fails.

| Env | Meaning |
|---|---|
| `VS_JELLYFIN_URL` | `http(s)://host:port`, no credentials/query |
| `VS_JELLYFIN_API_KEY` | secret; never logged, in `repr`, or returned to clients |
| `VS_JELLYFIN_PATH_MAP` | JSON array of `{"jf_prefix", "root_id", "prefix"?, "ignore_case"?}`: Jellyfin path `<jf_prefix>/<prefix>/<rel_path>` ⇔ `(root_id, rel_path)`. `root_id` must be a configured root. Matching is exact on whole path strings (so `/volume1/videoX` never matches `/volume1/video`); a backslash-style `jf_prefix` uses `\\` separators; case-folding only with `ignore_case: true`. Unmapped paths get no match. |
| `VS_JELLYFIN_TIMEOUT` | seconds per upstream request (default 10) |

One in-memory catalog of Movie items (`/Items?IncludeItemTypes=Movie&Recursive=true&Fields=Path,ProductionYear`, paged) is cached 600 s;
lookups are dict hits and nothing is stored in the DB. A failed build keeps any stale catalog and is retried after 30 s.
- `GET /capabilities` gains `jellyfin: {available, reason}` (`not configured`, or the last upstream error class; no network call is made by this route).
- `GET /scans/{id}` items gain `jellyfin: {title, year, poster_url} | null`; any Jellyfin failure yields `null`, never a failed response.
- `GET /jellyfin/poster/{item_id}`: `item_id` must match `^[A-Za-z0-9]{1,64}$` (else `422`); `404` when unconfigured; `502` on upstream failure or a non-image reply; otherwise the image with `Cache-Control: public, max-age=86400`. The server builds the upstream URL itself.

## Processing orchestration (phase 4; `videosvc/processing.py`)

- `VS_PROCESSING=fake|real` (default `fake` = `FakeAdapter`; other values refuse to start). `real` selects `RealProcessingAdapter`, but without
  `VS_HPPC` no backend or GPU-session provider exists, so `restore|upscale|both` jobs fail with `outcome: not_configured` (with it, see HPPC below). `/capabilities`
  reports `adapter`, `real_backends_configured` (true only with `VS_HPPC`), `operations` (real+HPPC: `restore`, `upscale`, `both`, `web`) and `disabled_operations`. `VS_RESTORE_TIMEOUT`/`VS_UPSCALE_TIMEOUT` (7200 s) are passed to backends.
- Injected protocols: `RestorationBackend.restore(src, dst, timeout) -> bool` (False = skipped), `UpscaleBackend.upscale(src, dst, timeout)`,
  `GpuSessionProvider.session()`. The session contract: enter = take the shared host lock, stop HyperQwen, verify its GPU is released; exit (success or
  failure) = verify GPU workers exited, recover and verify HyperQwen; either side raises on failure. `VS_GPU_SESSION_ACTIVE` is never used for it.
  Only a test fake exists. No CPU/Vulkan fallback.
- Flow: probe source → one GPU session for restore/upscale into `<job_dir>/.stage/`; each result is checked by ffprobe for non-empty valid video, finite positive duration within max(0.5 s, 1%), video-track count/dimensions, and, for sub-1080p upscale, output of exactly (k·W, k·H) where k is the R4a integer scale (see below). These checks do not enforce codec or audio/subtitle preservation. After session recovery, run web conversion/track checks, then publish by hard link without overwriting. With the HPPC backend `both` is one host job (see below); with separate backends `both` upscales only the verified restored intermediate and a restore failure/skip/invalid output stops immediately and publishes nothing.
- Names: `restore`, `both` → `<stem>-U.mp4`; `upscale` → `<stem>.mp4`. An existing output fails the job before the GPU is taken (`output_conflict`).
- Stages: `probe, gpu_session, restore, verify_restore, upscale, verify_upscale, web_check` (+ `web_probe/convert/verify/publish`), `publish`;
  failure keeps the failing stage, with `outcome` `restore_skipped|invalid_output|verify_failed|not_configured|output_conflict|...`.
- HPPC (`VS_PROCESSING=real` + `VS_HPPC`): `restore` and `upscale` each run as ONE host-broker call (`videosvc/hppc.py`, `deploy/hppc/`), which invokes one
  wrapper that holds the shared lock and recovers Qwen. Restore runs `/usr/local/bin/kukkiri restore IN -o OUT` (fixed argv, OUT in a root-owned scratch dir) and
  succeeds only on exit 0 plus exactly one anchored (log split on CR/LF) `done: OUT (R of T frames restored, N s)` line for that OUT with `0 < R <= T`. Clean zero (R = 0) is
  `restore_skipped`. The broker also reports `restore_skipped` for Kukkiri's recognized preflight exit 2 when the log contains one official skip record, no `done:` record, the scratch output directory is empty, and the wrapper confirms HyperQwen recovery. Other nonzero exits and missing, duplicate, malformed or mismatched completion records fail (`restore_failed`). The client re-checks R/T. The broker checks the video track, duration within max(0.5 s, 1%) of the source, and unchanged dimensions. The downloaded file passes the usual ffprobe validation before `-U` publication. `both` is ONE broker job (`ops: ["restore","upscale"]`) running the single `video-both` wrapper (one lock, one HyperQwen stop/restart): the broker checks the restore evidence (`Restored:` path, one `done:` record, 0<R<=T, dims/duration) and the upscale folder from that one log, and copies out only `out/upscale.mp4`; the service validates it as the exact R4a integer multiple of the source. If restore is skipped (official skip line or a clean zero) the original is upscaled instead and the result is named `<stem>.mp4` without `-U`. HyperQwen is restarted only if it was active before the job and no manual hold exists.
  Broker upscale of sub-1080p video runs native trtvideo (TensorRT FP16, no Docker) with the lowest integer scale whose output height is at least 1080: a 2× pass (`RealESRGAN_x2plus`) when 2h ≥ 1080, otherwise a 4× pass (`RealESRGAN_x4plus`), chained until 1080 is reached (720p → 2× → 1440p; 480p → 4× → 1920p; 240p → 4× then 2× → 1920p). The deliverable is exactly k× the source width and height (k = product of the passes); there is no FFmpeg resize or downscale. Engines are cached per model and pass input size under the service user's `trt-engines` directory and built on first use inside the GPU lock (a few minutes). Legacy one-argument operator mode runs one 2× `RealESRGAN_x2plus` pass. See `HANDOFF.md` for benchmark evidence and rollout status.
  Runtime transport is local. `VS_HPPC={"socket","staging"}` configures the systemd Unix socket and staging directory. The service reads the source into broker-prepared staging, makes one broker call with peer UID verification, and copies the result out.
- Other backends remain unverified; tests use fakes (`tests/test_processing.py`, `tests/test_hppc.py`).

## Job controls (pause/resume/cancel; migration `005_pause_cancel.sql`)

Statuses add `paused` (non-terminal) and `cancelled` (terminal). Controls act on the single active GPU job (one job runs at a time).
- `POST /jobs/{id}/cancel`: `queued` → 200 `{"status":"cancelled"}` (set directly); `running`/`paused` → 202 `{"status":"cancelling"}` (the worker writes `cancelled`, outcome `cancelled`, when the run returns; the API never forces it); terminal → 409; 502 broker unreachable.
- `POST /jobs/{id}/pause`: only `running` → 202 `{"status":"paused"}` (GPU process SIGSTOPped, GPU/lock stay held, Qwen untouched); else 409. `POST /jobs/{id}/resume`: only `paused` → 202 `{"status":"running"}`; else 409.
- 409 `no active job` when the broker has no running wrapper (e.g. a `web` job); 409 `not available` without `VS_HPPC` (except cancelling a queued job). A paused job becomes `interrupted` on service restart.
- Host side: `{"cmd":"control","action":"pause|resume|cancel"}` on the broker socket writes `/run/video-service/active.ctl`; the broker process running the wrapper (`active.json` = `{pgid, started}`) polls it every 0.5 s and signals the wrapper's process group (SIGSTOP / SIGCONT / SIGTERM, SIGKILL only after GRACE). Paused time extends the run timeout.

## Tests

`VS_TEST_DATABASE_URL=<disposable postgres url> python -m pytest tests -q` (needs `ffmpeg`/`ffprobe`; `tests/test_media.py::test_web_job_through_api` needs the database, the other media tests don't).

## Web UI (frontend/app; Vue 3 + Vite)

- Build: `cd frontend/app && npm install && npm run build` → writes `videosvc/static/` (`emptyOutDir`; generated, do not edit). Dev: `npm run dev` (Vite on :5173, proxies `/health /capabilities /scans /batches /jobs /jellyfin` to `127.0.0.1:8000`; start the API with `VS_PORT=8000`).
- Serve: if `videosvc/static/index.html` exists, `create_app` mounts it at `/` (`StaticFiles(html=True)`) after every API route; without a build the API behaves exactly as before. The wheel includes `static/**/*`; the Dockerfile does not run the Node build, so build before `docker build`.
