import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from videosvc.api import create_app
from videosvc.db import connect


def wait_status(client, job_id, want, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/jobs/{job_id}").json()
        if j["status"] in want:
            return j
        time.sleep(0.05)
    raise AssertionError(f"job stuck: {j}")


def test_health_capabilities(cfg):
    with TestClient(create_app(cfg)) as c:
        assert c.get("/health").json() == {"status": "ok"}
        assert c.get("/capabilities").json()["gpu"] is False


def test_list_files(cfg):
    with TestClient(create_app(cfg, run_worker=False)) as c:
        assert c.get("/files", params={"root_id": "r1"}).json() == {"files": ["fail.mp4", "sub/a.mp4"]}
        assert c.get("/files", params={"root_id": "zz"}).status_code == 422


def test_job_lifecycle_and_outputs(cfg):
    src = cfg.roots["r1"] / "sub" / "a.mp4"
    with TestClient(create_app(cfg)) as c:
        ids = {op: c.post("/jobs", json={"root_id": "r1", "path": "sub/a.mp4", "operation": op}).json()["id"]
               for op in ("upscale", "restore", "both")}
        done = {op: wait_status(c, i, {"succeeded", "failed"}) for op, i in ids.items()}
    assert {j["status"] for j in done.values()} == {"succeeded"}
    assert Path(done["upscale"]["output_path"]).name == "a.mp4"  # no -U without restoration
    assert Path(done["restore"]["output_path"]).name == "a-U.mp4"
    assert Path(done["both"]["output_path"]).name == "a-U.mp4"
    for j in done.values():
        assert Path(j["output_path"]).is_relative_to(cfg.work_dir)  # outputs never land in the media root
    assert src.read_bytes() == b"src"
    assert sorted(p.name for p in cfg.roots["r1"].rglob("*")) == ["a.mp4", "fail.mp4", "notes.txt", "sub"]


def test_failure_is_visible_and_not_retried(cfg):
    with TestClient(create_app(cfg)) as c:
        i = c.post("/jobs", json={"root_id": "r1", "path": "fail.mp4", "operation": "both"}).json()["id"]
        j = wait_status(c, i, {"failed", "succeeded"})
        assert j["status"] == "failed" and "fake restore failed" in j["error"] and j["output_path"] is None


@pytest.mark.parametrize("path", ["../x.mp4", "/etc/passwd", "notes.txt", "sub", "missing.mp4"])
def test_submit_rejects_bad_paths(cfg, path):
    with TestClient(create_app(cfg, run_worker=False)) as c:
        assert c.post("/jobs", json={"root_id": "r1", "path": path, "operation": "upscale"}).status_code == 422
        assert c.post("/jobs", json={"root_id": "zz", "path": "sub/a.mp4", "operation": "upscale"}).status_code == 422
        assert c.post("/jobs", json={"root_id": "r1", "path": "sub/a.mp4", "operation": "rm"}).status_code == 422
        assert c.get("/jobs/999").status_code == 404
    with connect(cfg.database_url) as db:
        assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0


def test_queued_job_survives_fresh_app_without_worker(cfg):
    with TestClient(create_app(cfg, run_worker=False)) as c:
        jid = c.post("/jobs", json={"root_id": "r1", "path": "sub/a.mp4", "operation": "upscale"}).json()["id"]
    with TestClient(create_app(cfg, run_worker=False)) as c:  # fresh lifecycle, same database
        time.sleep(0.3)
        j = c.get(f"/jobs/{jid}").json()
        assert (j["status"], j["output_path"], j["error"]) == ("queued", None, None)
    assert not (cfg.work_dir / "jobs" / str(jid)).exists()


def test_persistence_and_interruption_across_restart(cfg):
    # Worker off: jobs stay queued. A simulated crash leaves one job 'running'.
    with TestClient(create_app(cfg, run_worker=False)) as c:
        queued = c.post("/jobs", json={"root_id": "r1", "path": "sub/a.mp4", "operation": "upscale"}).json()["id"]
        running = c.post("/jobs", json={"root_id": "r1", "path": "sub/a.mp4", "operation": "restore"}).json()["id"]
        with connect(cfg.database_url) as db:
            db.execute("UPDATE jobs SET status='running', stage='restore' WHERE id=%s", (running,))
    # "Restart": new app instance on the same database, worker on.
    with TestClient(create_app(cfg)) as c:
        j = c.get(f"/jobs/{running}").json()
        assert j["status"] == "interrupted" and j["error"]
        assert wait_status(c, queued, {"succeeded"})["status"] == "succeeded"  # queued work survived
        time.sleep(0.3)
        assert c.get(f"/jobs/{running}").json()["status"] == "interrupted"  # never silently retried
        assert not (cfg.work_dir / "jobs" / str(running)).exists()
