import dataclasses
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from videosvc import scan as scanmod
from videosvc.adapter import FakeAdapter
from videosvc.api import create_app
from videosvc.config import Config
from videosvc.db import connect
from videosvc.media import MediaError
from videosvc.scan import ScanLimit, examine, identity, inventory, judge, run_scan_one, timestamps
from videosvc.worker import run_one

INFO = {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "10.0"},
        "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
                     "width": 640, "height": 480}]}


@pytest.fixture
def scfg(tmp_path):
    """DB-free config over a read-only root: a.mp4, d1/b.mkv, d1/d2/c.mp4, plus symlinks and a non-video."""
    root, outside = tmp_path / "sroot", tmp_path / "outside"
    (root / "d1" / "d2").mkdir(parents=True)
    outside.mkdir()
    (root / "a.mp4").write_bytes(b"aaaa")
    (root / "d1" / "b.mkv").write_bytes(b"bbbb")
    (root / "d1" / "d2" / "c.mp4").write_bytes(b"cccc")
    (root / "notes.txt").write_text("x")
    (outside / "x.mp4").write_bytes(b"xxxx")
    (root / "link.mp4").symlink_to(root / "a.mp4")
    (root / "escape.mp4").symlink_to(outside / "x.mp4")
    (root / "linkdir").symlink_to(root / "d1")
    (root / "outdir").symlink_to(outside)
    root.chmod(0o555)
    yield Config(database_url="postgresql://unused", roots={"s": root.resolve()}, work_dir=(tmp_path / "work").resolve(),
                 poll_seconds=0.05)
    root.chmod(0o755)


@pytest.fixture
def dbcfg(cfg, scfg):
    return dataclasses.replace(scfg, database_url=cfg.database_url)


class Det:
    name, available, reason = "fake", True, None

    def __init__(self, positive=()):
        self.positive, self.seen = set(positive), 0

    def detect(self, frame):
        self.seen += 1
        # real ffmpeg writes PNG bytes; fake_run writes UTF-8 source names
        return frame.read_text(errors="ignore") in self.positive


@pytest.fixture
def fake_media(monkeypatch):
    """Fake ffprobe/ffmpeg: records seek times, writes the source name into each frame. `fail` = frame indexes to fail."""
    st = {"ss": [], "fail": set()}

    def fake_run(argv, timeout):
        st["ss"].append(argv[argv.index("-ss") + 1])
        if len(st["ss"]) - 1 in st["fail"]:
            raise MediaError("decode failed", "tool_error")
        Path(argv[-1]).write_text(Path(argv[argv.index("-i") + 1]).name)
        return ""

    monkeypatch.setattr(scanmod, "probe", lambda cfg, p: INFO)
    monkeypatch.setattr(scanmod, "_run", fake_run)
    return st


def wait_scan(client, sid, timeout=5):
    import time
    end = time.time() + timeout
    while time.time() < end:
        s = client.get(f"/scans/{sid}").json()
        if s["status"] in ("completed", "failed", "interrupted"):
            return s
        time.sleep(0.05)
    raise AssertionError(f"scan stuck: {s}")


def count(cfg, table):
    with connect(cfg.database_url) as c:
        return c.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


# ---- inventory / sampling (no DB) ----

def test_inventory_skips_symlinks_and_non_video(scfg):
    root = scfg.roots["s"]
    assert inventory(scfg, root, root) == ["a.mp4", "d1/b.mkv", "d1/d2/c.mp4"]
    assert inventory(scfg, root, root / "d1") == ["d1/b.mkv", "d1/d2/c.mp4"]  # root-relative, not start-relative


@pytest.mark.parametrize("limit", [{"scan_max_files": 2}, {"scan_max_depth": 1}, {"scan_max_entries": 3}])
def test_inventory_limits(scfg, limit):
    with pytest.raises(ScanLimit):
        inventory(dataclasses.replace(scfg, **limit), scfg.roots["s"], scfg.roots["s"])


def test_timestamps_are_32_midpoints():
    t = timestamps(64.0)
    assert len(t) == 32 and t[0] == 1.0 and t[31] == 64.0 * 31.5 / 32
    assert t == [64.0 * (j + 0.5) / 32 for j in range(32)]


def test_identity_changes_with_content_and_refuses_symlink(scfg):
    root = scfg.roots["s"]
    a = identity(root / "a.mp4")
    assert set(a) == {"size", "mtime_ns", "inode", "sample_hash"} and a == identity(root / "a.mp4")
    (root / "a.mp4").write_bytes(b"aaab")
    assert identity(root / "a.mp4")["sample_hash"] != a["sample_hash"]
    with pytest.raises(OSError):
        identity(root / "link.mp4")  # O_NOFOLLOW


def test_examine_samples_exactly_32_midpoints(scfg, fake_media, tmp_path):
    det = Det()
    r = examine(scfg, det, scfg.roots["s"] / "a.mp4", tmp_path)
    assert fake_media["ss"] == [f"{t:.3f}" for t in timestamps(10.0)] and len(fake_media["ss"]) == 32
    assert (r["decoded"], r["positive"], r["errors"]) == (32, 0, []) and det.seen == 32
    assert judge(r, False)[0] == "not_detected"


def test_31_of_32_is_inconclusive_unless_positive(scfg, fake_media, tmp_path):
    fake_media["fail"] = {5}
    r = examine(scfg, Det(), scfg.roots["s"] / "a.mp4", tmp_path)
    assert r["decoded"] == 31 and judge(r, False)[0] == "inconclusive"
    fake_media["ss"].clear()
    r = examine(scfg, Det({"a.mp4"}), scfg.roots["s"] / "a.mp4", tmp_path)
    assert judge(r, False)[0] == "detected"


def test_judge_never_guesses_thresholds():
    r = {"positive": 0, "decoded": 32, "errors": []}
    assert judge(r, True)[1] == "review" and any("earlier scan" in x for x in judge(r, True)[2])
    assert judge({**r, "positive": 1}, False)[1] == "review"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_real_ffmpeg_extracts_32_frames(scfg, tmp_path):
    out = tmp_path / "real.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=10",
                    "-pix_fmt", "yuv420p", str(out)], check=True)
    det = Det()
    r = examine(scfg, det, out, tmp_path)
    assert (r["decoded"], r["errors"], det.seen) == (32, [], 32)


# ---- API / DB ----

def test_scan_path_safety(dbcfg):
    with TestClient(create_app(dbcfg, run_worker=False)) as c:
        for root, path in [("s", "../x"), ("s", "/etc"), ("s", "linkdir"), ("s", "outdir"), ("s", "a.mp4"),
                           ("s", "missing"), ("s", "d1/../d1"), ("zz", "")]:
            assert c.post("/scans", json={"root_id": root, "path": path}).status_code == 422, (root, path)
        assert c.get("/scans/999").status_code == 404
    assert count(dbcfg, "scans") == 0


def test_absent_detector_is_inconclusive_and_truthful(dbcfg, fake_media):
    with TestClient(create_app(dbcfg)) as c:  # production default detector
        d = c.get("/capabilities").json()["scan"]
        assert d["detector"]["available"] is False and d["samples"] == 32 and d["detector"]["reason"]
        s = wait_scan(c, c.post("/scans", json={"root_id": "s"}).json()["id"])
    assert s["status"] == "completed" and len(s["items"]) == 3
    assert {i["finding"] for i in s["items"]} == {"inconclusive"}
    assert all(i["frames_decoded"] == 0 and "detector unavailable" in i["error"] for i in s["items"])
    assert s["counts"]["inconclusive"] == 3 and s["counts"]["detected"] == 0
    assert fake_media["ss"] == []  # nothing decoded when nothing can judge it
    assert all(i["identity"]["sample_hash"] for i in s["items"])


def test_scan_persists_findings_and_never_queues_jobs(dbcfg, fake_media):
    det = Det({"c.mp4"})
    with TestClient(create_app(dbcfg, run_worker=False, detector=det)) as c:
        sid = c.post("/scans", json={"root_id": "s", "path": "d1"}).json()["id"]
        assert c.get(f"/scans/{sid}").json()["status"] == "queued"
        assert run_scan_one(dbcfg, det) and not run_scan_one(dbcfg, det)
        s = c.get(f"/scans/{sid}").json()
    assert s["status"] == "completed" and s["rel_path"] == "d1"
    f = {i["rel_path"]: i for i in s["items"]}
    assert set(f) == {"d1/b.mkv", "d1/d2/c.mp4"}
    assert f["d1/d2/c.mp4"]["finding"] == "detected" and f["d1/b.mkv"]["finding"] == "not_detected"
    assert f["d1/b.mkv"]["frames_decoded"] == 32 and f["d1/b.mkv"]["meta"]["video"]["width"] == 640
    assert s["counts"]["detected"] == 1 and s["counts"]["not_detected"] == 1
    assert count(dbcfg, "jobs") == 0 and count(dbcfg, "batches") == 0


def test_prior_positive_then_negative_needs_review(dbcfg, fake_media):
    pos, neg = Det({"a.mp4"}), Det()
    with TestClient(create_app(dbcfg, run_worker=False, detector=pos)) as c:
        c.post("/scans", json={"root_id": "s"})
        run_scan_one(dbcfg, pos)
        c.post("/scans", json={"root_id": "s"})
        run_scan_one(dbcfg, neg)
        first, second = (c.get(f"/scans/{i}").json() for i in (1, 2))
    a1 = next(i for i in first["items"] if i["rel_path"] == "a.mp4")
    a2 = next(i for i in second["items"] if i["rel_path"] == "a.mp4")
    assert a1["finding"] == "detected" and not a1["prior_positive"]
    assert a2["finding"] == "not_detected" and a2["prior_positive"] and a2["recommendation"] == "review"
    assert any("earlier scan" in r for r in a2["reasons"])


def test_scan_limit_fails_scan_and_blocks_batch(dbcfg, fake_media):
    cfg = dataclasses.replace(dbcfg, scan_max_files=1)
    det = Det()
    with TestClient(create_app(cfg, run_worker=False, detector=det)) as c:
        sid = c.post("/scans", json={"root_id": "s"}).json()["id"]
        run_scan_one(cfg, det)
        s = c.get(f"/scans/{sid}").json()
        assert s["status"] == "failed" and "video files" in s["error"]
        r = c.post("/batches", json={"scan_id": sid, "confirmed": True, "selections": [{"item_id": 1, "action": "web"}]})
        assert r.status_code == 409
    assert count(dbcfg, "jobs") == 0


def done_scan(c, cfg, det):
    sid = c.post("/scans", json={"root_id": "s"}).json()["id"]
    run_scan_one(cfg, det)
    return sid, {i["rel_path"]: i["id"] for i in c.get(f"/scans/{sid}").json()["items"]}


def post_batch(c, sid, sels, confirmed=True):
    return c.post("/batches", json={"scan_id": sid, "confirmed": confirmed,
                                    "selections": [{"item_id": i, "action": a} for i, a in sels]})


@pytest.mark.parametrize("body", [{"confirmed": False}, {}, {"confirmed": "true"}, {"confirmed": 1}])
def test_batch_requires_explicit_true(dbcfg, fake_media, body):
    det = Det()
    with TestClient(create_app(dbcfg, run_worker=False, detector=det)) as c:
        sid, ids = done_scan(c, dbcfg, det)
        r = c.post("/batches", json={"scan_id": sid, "selections": [{"item_id": ids["a.mp4"], "action": "web"}], **body})
        assert r.status_code == 422
    assert count(dbcfg, "jobs") == 0 and count(dbcfg, "batches") == 0


def test_batch_queues_only_selected_non_skip(dbcfg, fake_media):
    det = Det()
    with TestClient(create_app(dbcfg, run_worker=False, detector=det)) as c:
        sid, ids = done_scan(c, dbcfg, det)
        r = post_batch(c, sid, [(ids["a.mp4"], "restore"), (ids["d1/b.mkv"], "skip")])
        assert r.status_code == 201
        body = r.json()
    assert len(body["job_ids"]) == 1 and body["skipped"] == [ids["d1/b.mkv"]]
    with connect(dbcfg.database_url) as db:
        jobs = db.execute("SELECT rel_path, operation, status, source_identity FROM jobs").fetchall()
    assert [(j["rel_path"], j["operation"], j["status"]) for j in jobs] == [("a.mp4", "restore", "queued")]
    assert jobs[0]["source_identity"]["sample_hash"]  # c.mp4 (unselected) and skipped b.mkv have no job


def test_batch_rejects_invalid_selections_atomically(dbcfg, fake_media):
    det = Det()
    with TestClient(create_app(dbcfg, run_worker=False, detector=det)) as c:
        sid, ids = done_scan(c, dbcfg, det)
        good = (ids["a.mp4"], "upscale")
        assert post_batch(c, sid, [good, (99999, "web")]).status_code == 422  # unknown item
        assert post_batch(c, sid, [good, good]).status_code == 422  # duplicate
        assert c.post("/batches", json={"scan_id": sid, "confirmed": True,
                                        "selections": [{"item_id": ids["a.mp4"], "action": "rm"}]}).status_code == 422
        assert c.post("/batches", json={"scan_id": sid, "confirmed": True, "selections": []}).status_code == 422
        assert post_batch(c, 12345, [good]).status_code == 404
        with connect(dbcfg.database_url) as db:  # a scan that is not completed cannot back a batch
            q = db.execute("INSERT INTO scans (root_id, rel_path, status) VALUES ('s','','running') RETURNING id").fetchone()["id"]
        assert post_batch(c, q, [good]).status_code == 409
        # an item belonging to another scan is not valid for this one
        sid2, ids2 = done_scan(c, dbcfg, det)
        assert post_batch(c, sid, [good, (ids2["d1/b.mkv"], "web")]).status_code == 422
    assert count(dbcfg, "jobs") == 0 and count(dbcfg, "batches") == 0


def test_stale_source_rejects_whole_batch(dbcfg, fake_media):
    det = Det()
    root = dbcfg.roots["s"]
    with TestClient(create_app(dbcfg, run_worker=False, detector=det)) as c:
        sid, ids = done_scan(c, dbcfg, det)
        (root / "d1" / "b.mkv").write_bytes(b"changed!")
        r = post_batch(c, sid, [(ids["a.mp4"], "web"), (ids["d1/b.mkv"], "web")])
        assert r.status_code == 409
        assert [p["item_id"] for p in r.json()["detail"]["stale_or_invalid"]] == [ids["d1/b.mkv"]]
        # a stale item that is only skipped does not block the batch
        assert post_batch(c, sid, [(ids["a.mp4"], "web"), (ids["d1/b.mkv"], "skip")]).status_code == 201
    assert count(dbcfg, "jobs") == 1


def test_identity_rechecked_before_execution(dbcfg, fake_media):
    det = Det()
    root = dbcfg.roots["s"]
    with TestClient(create_app(dbcfg, run_worker=False, detector=det)) as c:
        sid, ids = done_scan(c, dbcfg, det)
        ok = post_batch(c, sid, [(ids["a.mp4"], "upscale"), (ids["d1/d2/c.mp4"], "upscale")]).json()["job_ids"]
        (root / "d1" / "d2" / "c.mp4").write_bytes(b"changed after confirmation")
        while run_one(dbcfg, FakeAdapter()):
            pass
        jobs = {i: c.get(f"/jobs/{i}").json() for i in ok}
    assert jobs[ok[0]]["status"] == "succeeded"
    assert jobs[ok[1]]["status"] == "failed" and jobs[ok[1]]["outcome"] == "stale_source" and not jobs[ok[1]]["output_path"]
