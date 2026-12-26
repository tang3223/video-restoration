import threading
from pathlib import PurePosixPath

from .adapter import FakeAdapter
from .config import Config
from .db import connect
from .media import convert_web
from .paths import resolve_source
from .publish import PublishError, check_not_source, publish, publish_name
from .processing import build_adapter
from .scan import StaleSource, UnavailableDetector, identity, run_scan_one

CLAIM = """
UPDATE jobs SET status='running', stage='starting', updated_at=now()
WHERE id = (SELECT id FROM jobs WHERE status='queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
RETURNING id, root_id, rel_path, operation, source_identity
"""


def run_one(cfg: Config, adapter) -> bool:
    """Claim and execute one queued job. Returns False if the queue was empty."""
    with connect(cfg.database_url) as c:
        job = c.execute(CLAIM).fetchone()
        if job is None:
            return False

        def set_stage(s: str):
            c.execute("UPDATE jobs SET stage=%s, updated_at=now() WHERE id=%s", (s, job["id"]))

        try:
            # Re-resolve at run time: the tree may have changed since submission.
            src = resolve_source(cfg.roots, job["root_id"], job["rel_path"])
            if job["source_identity"] is not None and identity(src) != job["source_identity"]:
                raise StaleSource("source changed since the scan; re-scan and confirm again")
            job_dir = cfg.work_dir / "jobs" / str(job["id"])
            root = (cfg.publish_roots or {}).get(job["root_id"])
            # Only real writes are published: never FakeAdapter output, never a compatible skip (out is None).
            will_publish = bool(root) and (job["operation"] == "web" or not isinstance(adapter, FakeAdapter))
            # Required but unmapped: fail before any GPU work (web: only once it is known a file was produced).
            must_publish = cfg.publish_required and not root and not isinstance(adapter, FakeAdapter)
            if must_publish and job["operation"] != "web":
                raise PublishError("publication is required but no publish view is configured for this root",
                                   "publish_not_configured")
            if will_publish and job["operation"] != "web":  # fail before any GPU work
                check_not_source(src, publish_name(src, job["operation"]))
            if job["operation"] == "web":
                outcome, out = convert_web(cfg, src, job_dir, set_stage)
            else:
                outcome, out = None, adapter.run(src, job["operation"], job_dir, set_stage)
            pub = None
            if out and job["operation"] == "web" and cfg.publish_required and not root:
                raise PublishError("publication is required but no publish view is configured for this root",
                                   "publish_not_configured")
            if out and will_publish:
                # web can only know after conversion whether it produced a file (a compatible skip has none)
                # `both` whose restore was skipped is only upscaled: the adapter names it without `-U`
                pname = out.name if job["operation"] == "both" else publish_name(src, job["operation"])
                check_not_source(src, pname)
                set_stage("nas_publish")
                pub = publish(root, PurePosixPath(job["rel_path"]).parent.as_posix(), pname, out)
            c.execute("UPDATE jobs SET status='succeeded', stage='done', output_path=%s, published_path=%s,"
                      " outcome=%s, updated_at=now() WHERE id=%s",
                      (str(out) if out else None, pub, outcome, job["id"]))
        except Exception as e:  # failures are visible, never retried
            outcome = getattr(e, "outcome", None)
            status = "cancelled" if outcome == "cancelled" else "failed"
            c.execute("UPDATE jobs SET status=%s, error=%s, outcome=%s, updated_at=now() WHERE id=%s",
                      (status, str(e), outcome, job["id"]))
    return True


def worker_loop(cfg: Config, stop: threading.Event, adapter=None, detector=None) -> None:
    adapter = adapter or build_adapter(cfg)
    detector = detector or UnavailableDetector()
    while not stop.is_set():
        try:
            busy = run_scan_one(cfg, detector) or run_one(cfg, adapter)
        except Exception:  # DB hiccup: back off, keep the worker alive
            busy = False
        if not busy:
            stop.wait(cfg.poll_seconds)
