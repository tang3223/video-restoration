"""Pause/resume/cancel at the API, worker and DB layers. PostgreSQL-backed (skipped without VS_TEST_DATABASE_URL);
the host broker is replaced by a fake `send_control`, so no socket, GPU or HPPC is involved."""
import dataclasses
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from videosvc import api as api_mod
from videosvc.api import create_app
from videosvc.db import connect, mark_interrupted, migrate
from videosvc.hppc import HppcConfig
from videosvc.media import MediaError
from videosvc.worker import run_one


def add(cfg, status="queued"):
    migrate(cfg.database_url)
    with connect(cfg.database_url) as c:
        return c.execute("INSERT INTO jobs (root_id, rel_path, operation, status) VALUES ('r1','sub/a.mp4','upscale',%s)"
                         " RETURNING id", (status,)).fetchone()["id"]


def status(cfg, i):
    with connect(cfg.database_url) as c:
        return c.execute("SELECT status FROM jobs WHERE id=%s", (i,)).fetchone()["status"]


@pytest.fixture
def ctl(cfg, tmp_path, monkeypatch):
    """(client, cfg, calls, reply): a real-mode app (cfg.hppc set); `reply` is what the fake broker answers."""
    cfg = dataclasses.replace(cfg, hppc=HppcConfig(Path("/run/video-service/broker.sock"), str(tmp_path / "st")))
    calls, reply = [], {"v": {"ok": True}}
    monkeypatch.setattr(api_mod, "send_control", lambda sock, action: (calls.append((str(sock), action)), reply["v"])[1])
    with TestClient(create_app(cfg, run_worker=False)) as c:
        yield c, cfg, calls, reply


def test_cancel_queued_is_direct_and_never_calls_the_broker(ctl):
    c, cfg, calls, _ = ctl
    i = add(cfg)
    r = c.post(f"/jobs/{i}/cancel")
    assert (r.status_code, r.json()) == (200, {"status": "cancelled"}) and status(cfg, i) == "cancelled" and calls == []
    assert c.post(f"/jobs/{i}/cancel").status_code == 409  # now terminal


@pytest.mark.parametrize("st", ["succeeded", "failed", "cancelled", "interrupted"])
def test_cancel_terminal_is_409_and_unknown_is_404(ctl, st):
    c, cfg, calls, _ = ctl
    i = add(cfg, st)
    assert c.post(f"/jobs/{i}/cancel").status_code == 409 and calls == [] and status(cfg, i) == st
    assert c.post("/jobs/99999/cancel").status_code == 404


@pytest.mark.parametrize("st", ["running", "paused"])
def test_cancel_active_signals_broker_and_leaves_the_status_to_the_worker(ctl, st):
    c, cfg, calls, _ = ctl
    i = add(cfg, st)
    r = c.post(f"/jobs/{i}/cancel")
    assert (r.status_code, r.json()) == (202, {"status": "cancelling"})
    assert calls == [("/run/video-service/broker.sock", "cancel")] and status(cfg, i) == st  # not optimistic


def test_cancel_when_nothing_is_active_or_broker_down(ctl):
    c, cfg, calls, reply = ctl
    i = add(cfg, "running")
    reply["v"] = {"ok": False, "error": "no active job", "no_active": True}
    assert c.post(f"/jobs/{i}/cancel").status_code == 202 and status(cfg, i) == "running"  # may have just finished
    reply["v"] = None
    assert c.post(f"/jobs/{i}/cancel").status_code == 502 and status(cfg, i) == "running"


def test_pause_and_resume_state_machine(ctl):
    c, cfg, calls, reply = ctl
    q, r_, p_ = add(cfg), add(cfg, "running"), add(cfg, "paused")
    assert c.post(f"/jobs/{q}/pause").status_code == 409 and c.post(f"/jobs/{p_}/pause").status_code == 409
    assert c.post(f"/jobs/{q}/resume").status_code == 409 and c.post(f"/jobs/{r_}/resume").status_code == 409
    assert calls == []
    res = c.post(f"/jobs/{r_}/pause")
    assert (res.status_code, res.json()) == (202, {"status": "paused"}) and status(cfg, r_) == "paused"
    res = c.post(f"/jobs/{r_}/resume")
    assert (res.status_code, res.json()) == (202, {"status": "running"}) and status(cfg, r_) == "running"
    assert [a for _, a in calls] == ["pause", "resume"]
    assert c.post("/jobs/99999/pause").status_code == 404


def test_pause_resume_failures_do_not_change_status(ctl):
    c, cfg, calls, reply = ctl
    r_, p_ = add(cfg, "running"), add(cfg, "paused")
    reply["v"] = {"ok": False, "error": "no active job", "no_active": True}
    assert c.post(f"/jobs/{r_}/pause").status_code == 409 and status(cfg, r_) == "running"  # e.g. a web job: no GPU run
    assert c.post(f"/jobs/{p_}/resume").status_code == 409 and status(cfg, p_) == "paused"
    reply["v"] = None
    assert c.post(f"/jobs/{r_}/pause").status_code == 502 and status(cfg, r_) == "running"


def test_controls_need_real_mode_except_cancelling_a_queued_job(cfg):
    with TestClient(create_app(cfg, run_worker=False)) as c:  # cfg.hppc is None
        r_ = add(cfg, "running")
        for a in ("pause", "cancel"):
            assert c.post(f"/jobs/{r_}/{a}").status_code == 409
        assert c.post(f"/jobs/{add(cfg, 'paused')}/resume").status_code == 409
        assert c.post(f"/jobs/{add(cfg)}/cancel").status_code == 200


def test_worker_maps_cancelled_outcome_to_cancelled_status(cfg):
    class Cancels:
        def run(self, *a):
            raise MediaError("cancelled by operator", "cancelled")

    class Fails:
        def run(self, *a):
            raise MediaError("boom", "upscale_failed")
    a, b = add(cfg), add(cfg)
    assert run_one(cfg, Cancels()) and run_one(cfg, Fails())
    with connect(cfg.database_url) as c:
        rows = {r["id"]: r for r in c.execute("SELECT id, status, error, outcome FROM jobs").fetchall()}
    assert (rows[a]["status"], rows[a]["error"], rows[a]["outcome"]) == ("cancelled", "cancelled by operator", "cancelled")
    assert (rows[b]["status"], rows[b]["outcome"]) == ("failed", "upscale_failed")


def test_mark_interrupted_flips_paused_as_well_as_running(cfg):
    ids = {st: add(cfg, st) for st in ("running", "paused", "queued", "cancelled", "succeeded")}
    assert mark_interrupted(cfg.database_url) == 2
    assert {st: status(cfg, i) for st, i in ids.items()} == {
        "running": "interrupted", "paused": "interrupted", "queued": "queued", "cancelled": "cancelled", "succeeded": "succeeded"}
