"""Real loopback HTTP smoke (uvicorn on 127.0.0.1, fake worker, disposable PostgreSQL, synthetic media).

Stale scanned input rejects the WHOLE confirmed batch (including an unchanged selection); a positive control
then confirms a fresh scan with unchanged selections queues and completes jobs without touching sources.
Needs VS_TEST_DATABASE_URL (via the `cfg` fixture) and ffmpeg.
"""
import dataclasses
import hashlib
import os
import shutil
import socket
import subprocess
import threading
import time

import httpx
import pytest
import uvicorn

from videosvc.api import create_app
from videosvc.db import connect

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


def make_video(path, duration):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=64x64:rate=10:duration={duration}",
                    "-pix_fmt", "yuv420p", str(path)], check=True)


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def until(fn, ok, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if ok(v):
            return v
        time.sleep(0.05)
    raise AssertionError(f"timed out: {v}")


@pytest.fixture
def live(cfg, tmp_path):
    """(client, cfg) for a real uvicorn server on an ephemeral loopback port, worker enabled (fake adapter)."""
    root = tmp_path / "smoke_media"
    root.mkdir()
    for name, dur in (("a.mp4", 1), ("b.mp4", 1), ("c.mp4", 2)):
        make_video(root / name, dur)
    root.chmod(0o555)
    scfg = dataclasses.replace(cfg, roots={"m": root.resolve()}, work_dir=(tmp_path / "smoke_work").resolve())
    assert scfg.processing == "fake"
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(create_app(scfg), log_level="warning"))
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    until(lambda: server.started, bool)
    with httpx.Client(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=10) as client:
        yield client, scfg
    server.should_exit = True
    t.join(15)
    sock.close()
    root.chmod(0o755)


def scan(c):
    sid = c.post("/scans", json={"root_id": "m"}).json()["id"]
    s = until(lambda: c.get(f"/scans/{sid}").json(), lambda s: s["status"] in ("completed", "failed", "interrupted"))
    assert s["status"] == "completed"
    return sid, {i["rel_path"]: i for i in s["items"]}


def batch(c, sid, sels):
    return c.post("/batches", json={"scan_id": sid, "confirmed": True,
                                    "selections": [{"item_id": i, "action": a} for i, a in sels]})


def table_count(cfg, table):
    with connect(cfg.database_url) as db:
        return db.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def test_stale_input_rejects_whole_batch_then_fresh_scan_succeeds(live):
    c, cfg = live
    root = cfg.roots["m"]
    assert c.get("/health").json() == {"status": "ok"}

    sid, items = scan(c)
    assert set(items) == {"a.mp4", "b.mp4", "c.mp4"}
    assert table_count(cfg, "jobs") == 0 and table_count(cfg, "batches") == 0

    # Replace b.mp4 after scanning (new inode, different content); a.mp4 stays unchanged.
    root.chmod(0o755)
    make_video(root / "b-new.mp4", 3)  # ffmpeg infers the muxer from the .mp4 suffix
    os.replace(root / "b-new.mp4", root / "b.mp4")
    root.chmod(0o555)
    hashes = {n: sha(root / n) for n in ("a.mp4", "b.mp4", "c.mp4")}

    r = batch(c, sid, [(items["a.mp4"]["id"], "upscale"), (items["b.mp4"]["id"], "web")])
    assert r.status_code == 409
    assert [p["item_id"] for p in r.json()["detail"]["stale_or_invalid"]] == [items["b.mp4"]["id"]]  # a.mp4 not blamed
    time.sleep(0.5)  # give the live worker a chance to (wrongly) pick something up
    assert table_count(cfg, "jobs") == 0 and table_count(cfg, "batches") == 0
    assert c.get("/jobs/1").status_code == 404
    assert not (cfg.work_dir / "jobs").exists() or not any((cfg.work_dir / "jobs").iterdir())
    assert {n: sha(root / n) for n in hashes} == hashes

    # Positive control: a fresh scan sees the replacement; unchanged selections now queue and complete.
    sid2, items2 = scan(c)
    assert items2["b.mp4"]["identity"] != items["b.mp4"]["identity"]
    assert items2["a.mp4"]["identity"] == items["a.mp4"]["identity"]
    r = batch(c, sid2, [(items2["a.mp4"]["id"], "upscale"), (items2["b.mp4"]["id"], "web")])
    assert r.status_code == 201 and len(r.json()["job_ids"]) == 2
    jobs = [until(lambda j=j: c.get(f"/jobs/{j}").json(), lambda x: x["status"] in ("succeeded", "failed"))
            for j in r.json()["job_ids"]]
    assert {j["status"] for j in jobs} == {"succeeded"}
    assert {j["rel_path"] for j in jobs} == {"a.mp4", "b.mp4"}  # unselected c.mp4 got no job
    assert table_count(cfg, "jobs") == 2 and table_count(cfg, "batches") == 1
    with connect(cfg.database_url) as db:
        idents = {j["rel_path"]: j["source_identity"] for j in db.execute("SELECT rel_path, source_identity FROM jobs")}
    assert idents == {n: items2[n]["identity"] for n in ("a.mp4", "b.mp4")}
    assert {n: sha(root / n) for n in hashes} == hashes  # sources untouched by processing
