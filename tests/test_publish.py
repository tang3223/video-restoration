"""NAS publication: unit tests need no DB; worker tests need PostgreSQL (and ffmpeg for the web ones)."""
import dataclasses
import os
import shutil
import subprocess

import pytest

from videosvc import publish as P
from videosvc.adapter import FakeAdapter
from videosvc.config import Config
from videosvc.db import connect, migrate
from videosvc.worker import run_one


@pytest.fixture
def view(tmp_path):
    root = tmp_path / "pub"
    (root / "sub").mkdir(parents=True)
    out = tmp_path / "out.mp4"
    out.write_bytes(b"deliverable" * 1000)
    return root, out


def test_publish_ok_and_no_temp_left(view):
    root, out = view
    dest = P.publish(root, "sub", "x-U.mp4", out)
    assert dest == str(root / "sub" / "x-U.mp4")
    assert (root / "sub" / "x-U.mp4").read_bytes() == out.read_bytes()
    assert sorted(p.name for p in (root / "sub").iterdir()) == ["x-U.mp4"]


def test_no_clobber(view):
    root, out = view
    (root / "sub" / "x.mp4").write_bytes(b"existing")
    with pytest.raises(P.PublishError) as e:
        P.publish(root, "sub", "x.mp4", out)
    assert e.value.outcome == "output_conflict"
    assert (root / "sub" / "x.mp4").read_bytes() == b"existing"
    assert [p.name for p in (root / "sub").iterdir()] == ["x.mp4"]


@pytest.mark.parametrize("rel", ["../x", "/abs", "a\\b", "sub/../.."])
def test_bad_relative_paths(view, rel):
    root, out = view
    with pytest.raises(P.PublishError):
        P.publish(root, rel, "x.mp4", out)


@pytest.mark.parametrize("name", ["", "a/b.mp4", "..", "."])
def test_bad_names(view, name):
    root, out = view
    with pytest.raises(P.PublishError):
        P.publish(root, "sub", name, out)


def test_symlinked_destination_dir_rejected(view, tmp_path):
    root, out = view
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    (root / "sub" / "deep").symlink_to(outside)
    for rel in ("link", "sub/deep"):
        with pytest.raises(P.PublishError):
            P.publish(root, rel, "x.mp4", out)
    assert list(outside.iterdir()) == []


def test_symlinked_publish_root_and_final_name(view, tmp_path):
    root, out = view
    link = tmp_path / "rootlink"
    link.symlink_to(root)
    with pytest.raises(P.PublishError):
        P.publish(link, "sub", "x.mp4", out)
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    (root / "sub" / "x.mp4").symlink_to(victim)  # dangling-or-not symlink at the final name is a conflict
    with pytest.raises(P.PublishError):
        P.publish(root, "sub", "x.mp4", out)
    assert victim.read_bytes() == b"keep"


def test_symlinked_produced_file_rejected(view, tmp_path):
    root, out = view
    ln = tmp_path / "ln.mp4"
    ln.symlink_to(out)
    with pytest.raises(P.PublishError):
        P.publish(root, "sub", "x.mp4", ln)
    assert list((root / "sub").iterdir()) == []


def test_hash_mismatch_leaves_nothing(view, monkeypatch):
    root, out = view
    real = P._sha
    calls = []

    def flaky(fd):
        calls.append(1)
        h = real(fd)
        return (("0" * 64, h[1]) if len(calls) == 2 else h)  # corrupt the verify pass of the copy

    monkeypatch.setattr(P, "_sha", flaky)
    with pytest.raises(P.PublishError) as e:
        P.publish(root, "sub", "x.mp4", out)
    assert e.value.outcome == "verify_failed"
    assert list((root / "sub").iterdir()) == []


def test_no_hardlink_support_fails_closed(view, monkeypatch):
    root, out = view

    def nolink(*a, **k):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", nolink)
    with pytest.raises(P.PublishError) as e:
        P.publish(root, "sub", "x.mp4", out)
    assert e.value.outcome == "publish_failed"
    assert list((root / "sub").iterdir()) == []


def test_publish_names_distinct(tmp_path):
    from pathlib import Path
    s = Path("a.mp4")
    names = {op: P.publish_name(s, op) for op in ("restore", "both", "upscale", "web")}
    assert names == {"restore": "a-U.mp4", "both": "a-U.mp4", "upscale": "a.mp4", "web": "a.mp4"}
    assert P.publish_name(Path("a.mkv"), "web") == "a.mp4"
    with pytest.raises(P.PublishError) as e:
        P.check_not_source(s, "a.mp4")
    assert e.value.outcome == "output_conflict"
    P.check_not_source(s, "a-U.mp4")
    P.check_not_source(Path("a.mkv"), "a.mp4")


def test_config_publish_roots_validation(tmp_path):
    media, pub, work = tmp_path / "m", tmp_path / "p", tmp_path / "w"
    for d in (media, pub, work):
        d.mkdir()
    (media / "sub").mkdir()
    media.chmod(0o555)
    base = dict(database_url="x", roots={"r1": media}, work_dir=work)
    try:
        Config(**base, publish_roots={"r1": pub})
        for bad in ({"nope": pub}, {"r1": media / "sub"}, {"r1": tmp_path}, {"r1": work}, {"r1": tmp_path / "missing"}):
            with pytest.raises(ValueError):
                Config(**base, publish_roots=bad)
    finally:
        media.chmod(0o755)


def test_single_rw_mount_may_be_read_and_publish_root(tmp_path):
    media, work = tmp_path / "m", tmp_path / "w"
    media.mkdir()
    work.mkdir()  # media stays writable: allowed only because it is also its own publish root
    Config(database_url="x", roots={"r1": media}, work_dir=work, publish_roots={"r1": media})
    with pytest.raises(ValueError, match="writable"):
        Config(database_url="x", roots={"r1": media}, work_dir=work)


# --- worker integration (PostgreSQL) ---

def enqueue(cfg, path, op):
    migrate(cfg.database_url)
    with connect(cfg.database_url) as c:
        return c.execute("INSERT INTO jobs (root_id, rel_path, operation) VALUES ('r1',%s,%s) RETURNING id",
                         (path, op)).fetchone()["id"]


def job(cfg, i):
    with connect(cfg.database_url) as c:
        return c.execute("SELECT * FROM jobs WHERE id=%s", (i,)).fetchone()


@pytest.fixture
def pcfg(cfg, tmp_path):
    pub = tmp_path / "pub"
    (pub / "sub").mkdir(parents=True)
    return dataclasses.replace(cfg, publish_roots={"r1": pub.resolve()}), pub


def test_fake_jobs_never_published(pcfg):
    cfg, pub = pcfg
    i = enqueue(cfg, "sub/a.mp4", "both")
    assert run_one(cfg, FakeAdapter())
    j = job(cfg, i)
    assert j["status"] == "succeeded" and j["published_path"] is None
    assert list(pub.rglob("*.mp4")) == []


def test_real_writing_job_published_distinct_and_conflict_fails(pcfg):
    cfg, pub = pcfg

    class Writes:  # stands in for a real adapter: writes a local output
        def run(self, src, op, job_dir, set_stage):
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "o.mp4").write_bytes(b"real")
            return job_dir / "o.mp4"

    (cfg.roots["r1"] / "sub" / "b.mkv").write_bytes(b"src")  # extension change: b.mkv -> b.mp4
    a, b = enqueue(cfg, "sub/b.mkv", "upscale"), enqueue(cfg, "sub/b.mkv", "upscale")
    assert run_one(cfg, Writes()) and run_one(cfg, Writes())
    ja, jb = job(cfg, a), job(cfg, b)
    assert ja["status"] == "succeeded" and ja["published_path"] == str(pub.resolve() / "sub" / "b.mp4")
    assert (pub / "sub" / "b.mp4").read_bytes() == b"real"
    assert jb["status"] == "failed" and jb["outcome"] == "output_conflict" and jb["published_path"] is None
    assert (cfg.roots["r1"] / "sub" / "b.mkv").read_bytes() == b"src"  # source untouched
    assert sorted(p.name for p in (pub / "sub").iterdir()) == ["b.mp4"]


def test_same_name_mp4_conflicts_even_if_original_absent_in_write_view(pcfg):
    cfg, pub = pcfg  # the write view has no a.mp4, so only the name comparison can catch this

    class Boom:
        def run(self, *a):
            raise AssertionError("must fail before processing")

    i = enqueue(cfg, "sub/a.mp4", "upscale")
    assert run_one(cfg, Boom())
    j = job(cfg, i)
    assert j["status"] == "failed" and j["outcome"] == "output_conflict" and j["published_path"] is None
    assert list((pub / "sub").iterdir()) == [] and (cfg.roots["r1"] / "sub" / "a.mp4").read_bytes() == b"src"


def test_unmapped_root_not_published(cfg):
    class Writes:
        def run(self, src, op, job_dir, set_stage):
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "o.mp4").write_bytes(b"real")
            return job_dir / "o.mp4"

    i = enqueue(cfg, "sub/a.mp4", "upscale")
    run_one(cfg, Writes())
    assert job(cfg, i)["status"] == "succeeded" and job(cfg, i)["published_path"] is None


needs_ff = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


def _mk(path, fast):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=25:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", *(["-movflags", "+faststart"] if fast else []),
                    str(path)], check=True)


@needs_ff
def test_web_remux_published_and_skip_not(pcfg):
    cfg, pub = pcfg
    root = cfg.roots["r1"]
    root.chmod(0o755)
    try:
        _mk(root / "sub" / "old.mkv", False)
        _mk(root / "sub" / "ok.mp4", True)
    finally:
        root.chmod(0o555)
    r, s = enqueue(cfg, "sub/old.mkv", "web"), enqueue(cfg, "sub/ok.mp4", "web")
    run_one(cfg, FakeAdapter()) and run_one(cfg, FakeAdapter())
    jr, js = job(cfg, r), job(cfg, s)
    assert jr["outcome"] == "remux" and jr["published_path"] == str(pub.resolve() / "sub" / "old.mp4")
    assert (pub / "sub" / "old.mp4").stat().st_size > 0
    assert js["outcome"] == "skip" and js["published_path"] is None
    assert sorted(p.name for p in (pub / "sub").iterdir()) == ["old.mp4"]


def test_required_publication_unconfigured_fails_closed(cfg):
    cfg = dataclasses.replace(cfg, publish_required=True)  # no publish_roots at all

    class Boom:
        def run(self, *a):
            raise AssertionError("must fail before processing")

    i = enqueue(cfg, "sub/a.mp4", "upscale")
    assert run_one(cfg, Boom())
    j = job(cfg, i)
    assert j["status"] == "failed" and j["outcome"] == "publish_not_configured" and j["output_path"] is None
    j2 = enqueue(cfg, "sub/a.mp4", "both")  # fake adapter produces no real deliverable: unaffected
    assert run_one(cfg, FakeAdapter()) and job(cfg, j2)["status"] == "succeeded"
