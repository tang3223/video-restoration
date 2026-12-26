"""Synthetic-media tests for the web operation. Unit tests need ffmpeg/ffprobe only; the API test also needs PostgreSQL."""
import hashlib
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from videosvc import media
from videosvc.api import create_app
from videosvc.config import Config

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                reason="ffmpeg/ffprobe not installed")

FAST = ("-movflags", "+faststart")


def mk(path, v=("libx264", "-pix_fmt", "yuv420p"), a=("aac",), extra=FAST):
    """Synthetic 640x480, 2 s clip. Test fixtures only; the service itself never CPU-encodes video."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=25:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", *v, "-c:a", *a, *extra,
                    str(path)], check=True)
    return path


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture
def mcfg(tmp_path):
    return Config(database_url="unused", roots={}, work_dir=tmp_path / "work")


def run(mcfg, src, tmp_path):
    job_dir = tmp_path / "job"
    stages = []
    before = sha(src)
    try:
        return media.convert_web(mcfg, src, job_dir, stages.append), job_dir
    finally:
        assert sha(src) == before  # source never modified


def test_compatible_is_skipped(mcfg, tmp_path):
    (outcome, out), job_dir = run(mcfg, mk(tmp_path / "ok.mp4"), tmp_path)
    assert (outcome, out) == ("skip", None) and not job_dir.exists()


def test_remux_adds_faststart(mcfg, tmp_path):
    src = mk(tmp_path / "nf.mp4", extra=())
    assert not media.fast_start(media.atoms(src))
    (outcome, out), job_dir = run(mcfg, src, tmp_path)
    assert outcome == "remux" and out == job_dir / "nf.mp4"
    assert media.fast_start(media.atoms(out))
    assert [p.name for p in job_dir.iterdir()] == ["nf.mp4"]  # no leftover partial


def test_remux_mkv_to_mp4(mcfg, tmp_path):
    (outcome, out), _ = run(mcfg, mk(tmp_path / "x.mkv", extra=()), tmp_path)
    assert outcome == "remux" and out.suffix == ".mp4"


def test_audio_only_conversion_copies_video(mcfg, tmp_path):
    (outcome, out), _ = run(mcfg, mk(tmp_path / "ac3.mp4", a=("ac3",)), tmp_path)
    assert outcome == "audio_aac"
    codecs = {s["codec_type"]: s["codec_name"] for s in media.probe(mcfg, out)["streams"]}
    assert codecs == {"video": "h264", "audio": "aac"}


def md5(path, sel):
    """Hash of the packets of one stream, copied without re-encoding."""
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", sel, "-c", "copy", "-f", "md5", "-"],
                          check=True, capture_output=True, text=True).stdout


def test_mixed_aac_ac3_converts_only_ac3(mcfg, tmp_path):
    src = tmp_path / "mix.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=25:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=880:duration=2", "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a:0", "aac", "-c:a:1", "ac3", str(src)], check=True)
    (outcome, out), _ = run(mcfg, src, tmp_path)
    assert outcome == "audio_aac"
    assert [s["codec_name"] for s in media.probe(mcfg, out)["streams"]] == ["h264", "aac", "aac"]
    assert md5(out, "0:v:0") == md5(src, "0:v:0") and md5(out, "0:a:0") == md5(src, "0:a:0")


def test_input_args_force_demuxer_and_drefs_only_for_mov(tmp_path):
    from pathlib import Path
    assert media.input_args(Path("a.MP4")) == ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0"]
    assert "-enable_drefs" not in media.input_args(Path("a.mkv")) and "matroska" in media.input_args(Path("a.mkv"))
    with pytest.raises(media.MediaError) as e:
        media.input_args(Path("list.m3u8"))
    assert e.value.outcome == "unsupported_container"


def test_video_reencode_fails_visibly_without_output(mcfg, tmp_path):
    with pytest.raises(media.MediaError, match="NVENC is not wired") as e:
        run(mcfg, mk(tmp_path / "old.mp4", v=("mpeg4",)), tmp_path)
    assert e.value.outcome == "video_reencode_required" and not (tmp_path / "job").exists()


def test_unsupported_subtitle_is_rejected_not_dropped(mcfg, tmp_path):
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    src = tmp_path / "sub.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=25:duration=2",
                    "-i", str(srt), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:s", "srt", str(src)], check=True)
    with pytest.raises(media.MediaError, match="refusing to drop") as e:
        run(mcfg, src, tmp_path)
    assert e.value.outcome == "unsupported_track"


def test_existing_output_is_not_overwritten(mcfg, tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "nf.mp4").write_text("precious")
    with pytest.raises(media.MediaError) as e:
        run(mcfg, mk(tmp_path / "nf.mp4", extra=()), tmp_path)
    assert e.value.outcome == "output_conflict"
    assert (job_dir / "nf.mp4").read_text() == "precious" and [p.name for p in job_dir.iterdir()] == ["nf.mp4"]


def test_failed_verification_publishes_nothing(mcfg, tmp_path, monkeypatch):
    def boom(*a):
        raise media.MediaError("duration mismatch", "verify_failed")
    monkeypatch.setattr(media, "verify", boom)
    with pytest.raises(media.MediaError):
        run(mcfg, mk(tmp_path / "nf.mp4", extra=()), tmp_path)
    assert list((tmp_path / "job").iterdir()) == []  # neither final nor partial


def test_timeout_is_reported(tmp_path):
    cfg = Config(database_url="unused", roots={}, work_dir=tmp_path / "w", probe_timeout=0.001)
    with pytest.raises(media.MediaError, match="timed out"):
        media.probe(cfg, mk(tmp_path / "ok.mp4"))


def test_web_job_through_api(cfg):
    root = cfg.roots["r1"]
    root.chmod(0o755)
    mk(root / "nf.mp4", extra=())
    mk(root / "ok.mp4")
    mk(root / "old.mp4", v=("mpeg4",))
    root.chmod(0o555)
    before = {n: sha(root / n) for n in ("nf.mp4", "ok.mp4", "old.mp4")}
    with TestClient(create_app(cfg)) as c:
        ids = {n: c.post("/jobs", json={"root_id": "r1", "path": n, "operation": "web"}).json()["id"]
               for n in before}
        res = {}
        for n, i in ids.items():
            end = time.time() + 30
            while (j := c.get(f"/jobs/{i}").json())["status"] in ("queued", "running") and time.time() < end:
                time.sleep(0.05)
            res[n] = j
    assert (res["nf.mp4"]["status"], res["nf.mp4"]["outcome"]) == ("succeeded", "remux")
    assert media.fast_start(media.atoms(__import__("pathlib").Path(res["nf.mp4"]["output_path"])))
    assert (res["ok.mp4"]["status"], res["ok.mp4"]["outcome"], res["ok.mp4"]["output_path"]) == (
        "succeeded", "skip", None)
    assert res["old.mp4"]["status"] == "failed" and res["old.mp4"]["outcome"] == "video_reencode_required"
    assert "NVENC" in res["old.mp4"]["error"] and res["old.mp4"]["output_path"] is None
    assert {n: sha(root / n) for n in before} == before
