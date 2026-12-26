import threading
from pathlib import Path as FsPath
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Path, Response
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StrictBool

from .config import Config
from .db import connect, mark_interrupted, migrate
from .hppc import send_control
from .jellyfin import JellyfinClient
from .paths import PathError, resolve_dir, resolve_source
from .kukkiri import build_detector
from .processing import build_adapter
from .scan import SAMPLES, ScanLimit, identity, inventory
from .worker import worker_loop


class JobIn(BaseModel):
    root_id: str
    path: str  # relative to the root
    operation: Literal["upscale", "restore", "both", "web"]


class ScanIn(BaseModel):
    root_id: str
    path: str = ""  # directory relative to the root; '' = the root


class Selection(BaseModel):
    item_id: int
    action: Literal["skip", "web", "upscale", "restore", "both"]


class BatchIn(BaseModel):
    scan_id: int
    confirmed: StrictBool
    selections: list[Selection] = Field(min_length=1)


def create_app(cfg: Config, run_worker: bool = True, detector=None, jellyfin=None) -> FastAPI:
    jellyfin = jellyfin or JellyfinClient.from_config(cfg)
    detector = detector or build_detector(cfg)  # does not import or start the model
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(app):
        migrate(cfg.database_url)
        mark_interrupted(cfg.database_url)
        t = None
        if run_worker:
            t = threading.Thread(target=worker_loop, args=(cfg, stop, None, detector), daemon=True)
            t.start()
        yield
        stop.set()
        if t:
            t.join(timeout=5)

    app = FastAPI(title="video-service", lifespan=lifespan)

    @app.get("/health")
    def health():
        with connect(cfg.database_url) as c:
            c.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/capabilities")
    def capabilities():
        # Real mode: only what the adapter enables (HPPC: restore, upscale and the single-job `both`).
        ai = ["upscale", "restore", "both"] if cfg.processing != "real" else sorted(getattr(build_adapter(cfg), "operations", ()) if cfg.hppc else ())
        return {"adapter": cfg.processing, "gpu": False, "real_backends_configured": bool(cfg.processing == "real" and cfg.hppc),
                "roots": sorted(cfg.roots), "publish": {"roots": sorted(cfg.publish_roots or {}), "required": cfg.publish_required},
                "operations": [*ai, "web"], "disabled_operations": [o for o in ("upscale", "restore", "both") if o not in ai], "web_video_reencode": False,
                "jellyfin": jellyfin.status(),
                "scan": {"detector": {"name": detector.name, "available": detector.available,
                                      "reason": detector.reason},
                         "samples": SAMPLES, "frame_decode": "cpu",
                         "limits": {"files": cfg.scan_max_files, "entries": cfg.scan_max_entries,
                                    "depth": cfg.scan_max_depth}}}

    @app.get("/files")
    def list_files(root_id: str):
        root = cfg.roots.get(root_id)
        if root is None:
            raise HTTPException(422, "unknown root_id")
        try:
            return {"files": inventory(cfg, root, root)}
        except ScanLimit as e:
            raise HTTPException(422, str(e))

    @app.post("/jobs", status_code=201)
    def submit(j: JobIn):
        try:
            resolve_source(cfg.roots, j.root_id, j.path)
        except PathError as e:
            raise HTTPException(422, str(e))
        with connect(cfg.database_url) as c:
            return c.execute(
                "INSERT INTO jobs (root_id, rel_path, operation) VALUES (%s,%s,%s)"
                " RETURNING id, status", (j.root_id, j.path, j.operation)).fetchone()

    @app.get("/jobs/{job_id}")
    def job(job_id: int):
        with connect(cfg.database_url) as c:
            r = c.execute("SELECT id, root_id, rel_path, operation, status, stage, error, output_path,"
                          " published_path, outcome, created_at, updated_at FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "no such job")
        return r

    TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")

    def _status(job_id: int) -> str:
        with connect(cfg.database_url) as c:
            r = c.execute("SELECT status FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "no such job")
        return r["status"]

    def _control(action: str) -> None:
        """Tell the host broker to act on its single active run; raises the HTTP error for every non-ok outcome."""
        if cfg.hppc is None:
            raise HTTPException(409, "not available")
        reply = send_control(cfg.hppc.socket, action)
        if reply is None:
            raise HTTPException(502, "host broker unreachable")
        if reply.get("no_active"):
            raise HTTPException(409, "no active job")
        if reply.get("ok") is not True:
            raise HTTPException(502, str(reply.get("error", "control failed"))[:300])

    def _set_status(job_id: int, frm: str, to: str) -> None:
        with connect(cfg.database_url) as c:  # guarded: never overwrite a terminal status the worker just wrote
            c.execute("UPDATE jobs SET status=%s, updated_at=now() WHERE id=%s AND status=%s", (to, job_id, frm))

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: int, response: Response):
        status = _status(job_id)
        if status in TERMINAL:
            raise HTTPException(409, f"job is {status}")
        if status == "queued":
            with connect(cfg.database_url) as c:
                n = c.execute("UPDATE jobs SET status='cancelled', updated_at=now() WHERE id=%s AND status='queued'",
                              (job_id,)).rowcount
            if n == 1:
                return {"status": "cancelled"}
            status = _status(job_id)  # the worker claimed it first
            if status in TERMINAL:
                raise HTTPException(409, f"job is {status}")
        try:
            _control("cancel")
        except HTTPException as e:
            if e.status_code != 409 or e.detail != "no active job":
                raise
            # may have just finished, or is not in its GPU run yet: never force a status; the worker writes the terminal one
        response.status_code = 202
        return {"status": "cancelling"}  # the worker sets 'cancelled' when the run returns

    @app.post("/jobs/{job_id}/pause", status_code=202)
    def pause_job(job_id: int):
        if (status := _status(job_id)) != "running":
            raise HTTPException(409, f"job is {status}, not running")
        _control("pause")
        _set_status(job_id, "running", "paused")
        return {"status": "paused"}

    @app.post("/jobs/{job_id}/resume", status_code=202)
    def resume_job(job_id: int):
        if (status := _status(job_id)) != "paused":
            raise HTTPException(409, f"job is {status}, not paused")
        _control("resume")
        _set_status(job_id, "paused", "running")
        return {"status": "running"}

    @app.post("/scans", status_code=201)
    def start_scan(s: ScanIn):
        try:
            d = resolve_dir(cfg.roots, s.root_id, s.path)
        except PathError as e:
            raise HTTPException(422, str(e))
        rel = "" if d == cfg.roots[s.root_id] else d.relative_to(cfg.roots[s.root_id]).as_posix()
        with connect(cfg.database_url) as c:
            return c.execute("INSERT INTO scans (root_id, rel_path) VALUES (%s,%s) RETURNING id, status",
                             (s.root_id, rel)).fetchone()

    @app.get("/scans/{scan_id}")
    def scan(scan_id: int):
        with connect(cfg.database_url) as c:
            r = c.execute("SELECT id, root_id, rel_path, status, error, counts, created_at, updated_at"
                          " FROM scans WHERE id=%s", (scan_id,)).fetchone()
            if r is None:
                raise HTTPException(404, "no such scan")
            r["items"] = c.execute(
                "SELECT id, rel_path, status, finding, identity, duration, meta, frames_decoded, frames_positive,"
                " error, prior_positive, recommendation, reasons FROM scan_items WHERE scan_id=%s ORDER BY id",
                (scan_id,)).fetchall()
        for it in r["items"]:
            try:
                it["jellyfin"] = jellyfin.meta_for(r["root_id"], it["rel_path"])
            except Exception:  # enrichment must never fail the response
                it["jellyfin"] = None
        return r

    @app.get("/jellyfin/poster/{item_id}")
    def poster(item_id: str = Path(pattern=r"^[A-Za-z0-9]{1,64}$")):
        if not jellyfin.configured:
            raise HTTPException(404, "jellyfin not configured")
        got = jellyfin.fetch_poster(item_id)
        if got is None:
            raise HTTPException(502, "poster unavailable")
        return Response(got[0], media_type=got[1], headers={"Cache-Control": "public, max-age=86400"})

    @app.post("/batches", status_code=201)
    def confirm_batch(b: BatchIn):
        if b.confirmed is not True:
            raise HTTPException(422, "explicit confirmation (confirmed: true) is required")
        ids = [s.item_id for s in b.selections]
        if len(set(ids)) != len(ids):
            raise HTTPException(422, "duplicate item_id in selections")
        # One transaction: every selection is validated before the first job row is written.
        with connect(cfg.database_url) as c, c.transaction():
            scan = c.execute("SELECT root_id, status FROM scans WHERE id=%s FOR SHARE", (b.scan_id,)).fetchone()
            if scan is None:
                raise HTTPException(404, "no such scan")
            if scan["status"] != "completed":
                raise HTTPException(409, f"scan is {scan['status']}, not completed")
            items = {r["id"]: r for r in c.execute(
                "SELECT id, rel_path, identity FROM scan_items WHERE scan_id=%s AND id = ANY(%s)",
                (b.scan_id, ids)).fetchall()}
            if set(ids) - set(items):
                raise HTTPException(422, f"items not in this scan: {sorted(set(ids) - set(items))}")
            problems = []
            for s in b.selections:
                if s.action == "skip":
                    continue
                it = items[s.item_id]
                try:
                    if not it["identity"]:
                        raise PathError("no source identity was recorded by the scan")
                    if identity(resolve_source(cfg.roots, scan["root_id"], it["rel_path"])) != it["identity"]:
                        raise PathError("source changed since the scan")
                except (PathError, OSError) as e:
                    problems.append({"item_id": s.item_id, "reason": str(e)})
            if problems:
                raise HTTPException(409, {"stale_or_invalid": problems})
            batch = c.execute("INSERT INTO batches (scan_id, selections) VALUES (%s,%s) RETURNING id",
                              (b.scan_id, Jsonb([s.model_dump() for s in b.selections]))).fetchone()
            job_ids = [c.execute(
                "INSERT INTO jobs (batch_id, root_id, rel_path, operation, source_identity)"
                " VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (batch["id"], scan["root_id"], items[s.item_id]["rel_path"], s.action,
                 Jsonb(items[s.item_id]["identity"]))).fetchone()["id"]
                for s in b.selections if s.action != "skip"]
        return {"batch_id": batch["id"], "job_ids": job_ids,
                "skipped": [s.item_id for s in b.selections if s.action == "skip"]}

    # LAST, so it never shadows an API route; absent build => API-only, as before.
    static = FsPath(__file__).parent / "static"
    if (static / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static, html=True))
    return app
