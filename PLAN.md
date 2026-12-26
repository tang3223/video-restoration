# Backend-first v1 plan for the video service

Claude Code (Sonnet, plan-only) read `AGENTS.md`, `PROJECT_SPEC.md`, `HANDOFF.md`, `CLAUDE.md`, and `RESEARCH.md` and made no project changes. The full source response is in the active Claude Code session `0ea772ef-94d2-42c9-88d6-93a5c35a36e1` (same working directory); this file keeps the actionable plan and decisions visible to other agents.

## Blocking decisions and discovered contradictions

1. **PostgreSQL topology:** spec calls for durable DB, while also limiting Terraform to an app role/database and excluding management of the shared HPPC cluster. Discover existing PostgreSQL ownership/topology first. Don't start a second database without checking the intended boundary.
2. **GPU arbitration:** container must not manage host services or mount Docker socket; lock and HyperQwen must remain host-controlled. Inspect the existing `/usr/local/libexec/hppc-video-gpu-wrapper` and sudoers. Prefer reuse; a host broker would be a separate, explicitly reviewed host component.
3. **AI tools in image:** discover how Kukkiri, CUDA Real-ESRGAN, weights, licenses, and FFmpeg/NVENC will be packaged or mounted. Real service inference in a container has not yet been verified.
4. **Project development model:** checked auth and performed a minimal Sonnet request successfully; actual model was `claude-sonnet-5-5`. Use Sonnet unless the user requests otherwise.
5. **Version control:** project directory is not a Git repo. Don't initialize Git or require worktrees without authorization. Work in the given directory and preserve the user's existing files.
6. **Stack proposal:** Python, FastAPI, psycopg 3, plain SQL migrations, PostgreSQL `FOR UPDATE SKIP LOCKED` single worker. This remains an implementation proposal; record decisions if the agent finds a better fit.
7. **Spec gaps:** no API cancellation endpoint/state despite a cancellation acceptance note; restore-only `-U` naming is defined but other output naming and publish directory aren't; source identity for stale batch selections is undefined; recommendation thresholds and subtitle conversion policy are undecided; strict interpretation marks any incomplete 32-frame scan inconclusive; historical positives should be retained in service DB only unless approved otherwise; define restore intermediate validity and the AI output encoder; pinning a local immutable image vs registry digest is unresolved; specify Terraform execution host and state protection.

## Read-only environment discovery needed before real integration

- Mini server: Python, Docker, FFmpeg/FFprobe, Terraform versions; whether a disposable PostgreSQL is available for development.
- HPPC: NFS mount and ownership; existing GPU wrapper contract/lock/sudoers; Kukkiri CLI/skip/output behavior; `video-upscale` flags/encoder/naming; detector file-list support and report schema; Python/CUDA/torch/weights versions and licenses; host FFmpeg NVENC; existing PostgreSQL topology; Terraform/provider availability; app uid/gid, disk and loopback ports; actual GPU-free check; services affected by Qwen stop.
- These checks are read-only and must not query or traverse all media. HPPC acceptance media must be a small, explicit fixture set only.

## Phases

### 0. Decisions and discovery
Resolve only architectural blockers for the first backend milestone: local app roots, Python stack, disposable PostgreSQL endpoint, and HTTP bind/port. Record remaining questions without making them blockers prematurely.

### 1. First coding milestone: PostgreSQL-backed API and fake media adapter
- Scaffold backend only; do not create any Vue/frontend code.
- PostgreSQL migrations for jobs/scans/items/batches; never SQLite.
- Health/capability endpoints, one-job submission and status retrieval.
- Validate root ID + relative path against traversal, absolute path, symlink escape, file type and configured root.
- One worker claims jobs with `SKIP LOCKED`; fake adapter creates isolated per-job output; on restart mark running work interrupted and do not retry silently.
- Localhost-only listener; deployment/config values are not hardcoded.
- Verify with disposable PostgreSQL: API transitions, persistence over restart, interrupted process not retried, path safety. Confirm no Vue or `package.json` was created.

### 2. Probe, web compatibility, and safe output publication
- Classify compatible/remux/transcode. Use NVENC only for video re-encoding; remux/AAC-only conversions need no video GPU encoder.
- Check tracks, duration and MP4 atom order. Publish atomically without overwriting, and fail visibly on name conflicts.
- Synthetic >=640x480 fixtures; verify compliant skip, stream-copy remux, unchanged source hash and no partial published files.

### 3. Folder scans, reports and confirmed batches
- Recursive bounded inventory; detect using exactly 32 midpoint samples; persist detected/not-detected/inconclusive/error; previous positive followed by negative needs review.
- Keep detector fake in unit tests initially. Batch submission binds to report, revalidates source identity, and queues only explicitly selected files.
- Verify positive/negative/error/31-of-32 behavior, stale-source rejection, prior-positive review, and no job for unselected items.

### 4. Processing orchestration with fake GPU-session adapter
- Restore → validate → upscale → web validation → publish, under one GPU session.
- Test stop/free/work/worker-exit/restart/health order on success and failure. A failed, skipped or invalid restore must never trigger upscale or publication.
- Add `-U` only to successfully restored final outputs.

### 5. Container packaging and small-fixture HPPC integration
- Build an immutable non-root image with explicit GPU injection and NVENC-capable FFmpeg; no privileged mode or Docker socket.
- Connect host arbitration through the verified existing mechanism or a separately approved minimal broker.
- Test a small named fixture set, in a disposable local directory: web skip/remux, NVENC, CUDA 2x, Kukkiri, 32-frame positive/negative/error, restore→upscale short-circuit, unchanged sources, Qwen recovery after success/failure.
- Never run acceptance across the whole NAS share.

### 6. Terraform deployment
- Pin provider versions and immutable image identity. Terraform may manage only app-specific DB role/database (if topology permits), service containers and service-owned persistent paths; never the shared PG cluster or unrelated services.
- Loopback binding; processing reads NAS through a read-only view. Publish verified HPPC-local artifacts beside their originals through scoped NAS write access, with atomic no-clobber publication. Protect state and keep secrets out of source.
- Review plan allow-list before apply. Verify fmt/validate, isolated deployment, clean repeat plan, data persistence, exact mounts/capabilities and safe teardown.

### 7. Docs and handoff
Publish actual API contract and build/deploy/rollback/state runbook. Update handoff only with actual executed commands and results.

### Vue approval gate
No Vue code/scaffold until backend verification, then present desktop/mobile design and wait for user approval.

## Scope intentionally omitted from v1 unless requirements change

ORM, authentication, watchers, multi-worker scheduling, old report import, CPU/Vulkan video-encode fallback, and cancellation API (currently unspecified). Clients can poll status; avoid adding SSE/WebSockets without need.
