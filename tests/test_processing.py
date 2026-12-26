"""Phase 4 orchestration tests: fake backends and a fake GPU session only. No GPU, model, Qwen or HPPC.
Needs ffmpeg/ffprobe for synthetic fixtures; no PostgreSQL."""
import hashlib
import shutil
import subprocess
from contextlib import contextmanager

import pytest

from videosvc import media
from videosvc.adapter import FakeAdapter
from videosvc.config import Config
from videosvc.media import MediaError
from videosvc.processing import NotConfigured, RealProcessingAdapter, build_adapter

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                reason="ffmpeg/ffprobe not installed")


def mk(path, size="640x480", faststart=True):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=25:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", *(["-movflags", "+faststart"] if faststart else []), str(path)], check=True)
    return path


class Rec:
    """Fake session + backends sharing one event log."""

    def __init__(self, tmp_path, restore="ok", upscale="ok", session_fail=False, faststart=True, big_size="2560x1920",
                 exit_fail=False, both="ok", restored=True):
        self.ev, self.restore_in, self.upscale_in, self.both_in = [], None, None, None
        self.mode = {"restore": restore, "upscale": upscale, "both": both}
        self.restored = restored
        self.session_fail, self.faststart, self.exit_fail = session_fail, faststart, exit_fail
        self.small, self.big = mk(tmp_path / "small.mp4", faststart=faststart), mk(tmp_path / "big.mp4", big_size)

    @contextmanager
    def session(self):
        if self.session_fail:
            raise RuntimeError("lock busy")
        self.ev.append("enter")
        try:
            yield
        finally:
            self.ev.append("exit")  # runs on failure too: Qwen recovery
            if self.exit_fail:
                raise RuntimeError("qwen recovery failed")

    def _out(self, kind, dst, good):
        m = self.mode[kind]
        if m == "raise":
            raise RuntimeError(f"{kind} crashed")
        if m == "empty":
            dst.write_bytes(b"")
        elif m == "garbage":
            dst.write_bytes(b"not a video")
        else:
            shutil.copy(good, dst)

    def restore(self, src, dst, timeout):
        self.ev.append("restore")
        self.restore_in = src
        if self.mode["restore"] == "skip":
            return False
        self._out("restore", dst, self.small)
        return True

    def upscale(self, src, dst, timeout):
        self.ev.append("upscale")
        self.upscale_in = src
        self._out("upscale", dst, self.big)

    def both(self, src, dst, timeout):  # the single combined host job: yields the final upscaled file
        self.ev.append("both")
        self.both_in = src
        self._out("both", dst, self.big)
        return self.restored


@pytest.fixture
def env(tmp_path):
    src = mk(tmp_path / "a.mp4")
    cfg = Config(database_url="unused", roots={}, work_dir=tmp_path / "work")
    return cfg, src, tmp_path / "job", tmp_path


def run(env, op, single_job=False, **kw):
    cfg, src, job, tmp = env
    r = Rec(tmp, **kw)
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    stages = []
    try:
        out = RealProcessingAdapter(cfg, r, r, r, both=r if single_job else None).run(src, op, job, stages.append)
    except Exception as e:  # the worker records any exception as a failed job
        out = e
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before  # original preserved
    return r, out, stages


def published(job):
    return sorted(p.name for p in job.iterdir()) if job.exists() else []


def test_restore_publishes_U(env):
    r, out, stages = run(env, "restore")
    assert out == env[2] / "a-U.mp4" and r.ev == ["enter", "restore", "exit"]
    assert published(env[2]) == ["a-U.mp4"] and media.fast_start(media.atoms(out))  # stage dir cleaned
    assert stages.index("verify_restore") < stages.index("web_check") < stages.index("publish")


def test_upscale_only_has_no_U(env):
    r, out, _ = run(env, "upscale")
    assert out.name == "a.mp4" and r.ev == ["enter", "upscale", "exit"] and r.upscale_in == env[1]
    assert published(env[2]) == ["a.mp4"]


def test_both_upscales_only_the_intermediate(env):
    r, out, stages = run(env, "both")
    assert out.name == "a-U.mp4" and r.ev == ["enter", "restore", "upscale", "exit"]  # one session
    assert r.restore_in == env[1] and r.upscale_in != env[1] and r.upscale_in.parent.parent.name == ".stage"
    assert stages.index("verify_restore") < stages.index("upscale") < stages.index("verify_upscale")
    assert published(env[2]) == ["a-U.mp4"]


def test_both_single_job_validates_final_integer_upscale_and_names_U(env):
    r, out, stages = run(env, "both", single_job=True)
    assert r.ev == ["enter", "both", "exit"] and r.both_in == env[1]  # ONE host job in one session; no separate stages
    assert out == env[2] / "a-U.mp4" and published(env[2]) == ["a-U.mp4"]
    assert media.probe(env[0], out)["streams"][0]["height"] == 1920  # 640x480 -> 4× per R4a
    assert stages.index("both") < stages.index("verify_both") < stages.index("web_check") < stages.index("publish")


def test_both_single_job_restore_skip_still_upscales_without_U(env):
    r, out, _ = run(env, "both", single_job=True, restored=False)
    assert r.ev == ["enter", "both", "exit"] and out == env[2] / "a.mp4" and published(env[2]) == ["a.mp4"]
    assert media.probe(env[0], out)["streams"][0]["height"] == 1920


@pytest.mark.parametrize("mode,outcome", [("empty", "invalid_output"), ("garbage", "tool_error"), ("raise", None)])
def test_both_single_job_bad_output_publishes_nothing(env, mode, outcome):
    r, out, _ = run(env, "both", single_job=True, both=mode)
    assert isinstance(out, Exception) and getattr(out, "outcome", None) == outcome
    assert r.ev == ["enter", "both", "exit"] and published(env[2]) == []


def test_both_single_job_final_must_be_integer_upscale(env):
    # the backend returned a restore-sized (unscaled) file: the final-file check must reject it
    r = run(env, "both", single_job=True, big_size="640x480")
    assert isinstance(r[1], MediaError) and r[1].outcome == "verify_failed" and published(env[2]) == []


def test_both_single_job_checks_before_gpu(env, tmp_path):
    cfg, src, job, tmp = env
    big = mk(tmp / "tall.mp4", "1920x1080")
    r = Rec(tmp)
    with pytest.raises(MediaError) as e:
        RealProcessingAdapter(cfg, r, r, r, both=r).run(big, "both", job, lambda s: None)
    assert e.value.outcome == "upscale_not_needed" and r.ev == []
    job.mkdir(exist_ok=True)
    (job / "a-U.mp4").write_bytes(b"x")
    r2, out, _ = run(env, "both", single_job=True)
    assert out.outcome == "output_conflict" and r2.ev == []


@pytest.mark.parametrize("mode,outcome", [("skip", "restore_skipped"), ("empty", "invalid_output"),
                                          ("garbage", "tool_error"), ("raise", None)])
def test_restore_failure_stops_everything(env, mode, outcome):
    r, out, _ = run(env, "both", restore=mode)
    assert isinstance(out, Exception) and getattr(out, "outcome", None) == outcome
    assert "upscale" not in r.ev and r.ev[-1] == "exit" and published(env[2]) == []


@pytest.mark.parametrize("mode", ["empty", "garbage", "raise"])
def test_upscale_failure_publishes_nothing(env, mode):
    r, out, _ = run(env, "both", upscale=mode)
    assert isinstance(out, Exception) and r.ev[-1] == "exit" and published(env[2]) == []


def test_dropped_subtitle_fails_verification(env, tmp_path):
    cfg, _, job, tmp = env
    (tmp_path / "s.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    sub = tmp_path / "sub.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(env[1]), "-i", str(tmp_path / "s.srt"), "-map", "0", "-map", "1",
                    "-c", "copy", "-c:s", "mov_text", str(sub)], check=True)
    r, out, _ = run((cfg, sub, job, tmp), "restore")  # fake restore output has no subtitle track
    assert getattr(out, "outcome", None) == "verify_failed" and published(job) == []


@pytest.mark.parametrize("size", ["1440x1080", "640x480", "1280x960", "1920x1080", "2560x1918", "2558x1920", "5120x3840"])
def test_upscale_must_be_rule_integer_multiple(env, size):  # non-integer, unchanged, 2× too small, wrong aspect, 2 px off, 8×
    r, out, _ = run(env, "upscale", big_size=size)
    assert getattr(out, "outcome", None) == "verify_failed" and r.ev[-1] == "exit" and published(env[2]) == []


@pytest.mark.parametrize("op", ["upscale", "both"])
def test_source_at_or_above_1080p_fails_before_gpu(env, tmp_path, op):
    cfg, _, job, tmp = env
    r, out, _ = run((cfg, mk(tmp_path / "hd.mp4", "1920x1080"), job, tmp), op)
    assert getattr(out, "outcome", None) == "upscale_not_needed" and r.ev == [] and published(job) == []


def test_exact_integer_multiple_output_is_accepted(env, tmp_path):
    from videosvc import processing
    cfg, src, _, _ = env
    ref = media.probe(cfg, src)  # 640x480 -> 4× (2× would be only 960p)
    assert processing.validate_video(cfg, mk(tmp_path / "ok.mp4", "2560x1920"), ref, to_1080p=True)


@pytest.mark.parametrize("h,k", [(720, 2), (540, 2), (539, 4), (480, 4), (360, 4), (270, 4), (269, 8), (240, 8),
                                 (1079, 2), (1080, 1), (2160, 1), (1, 2048)])
def test_rule_scale_is_greedy_lowest_integer(h, k):
    from videosvc.processing import rule_scale
    assert rule_scale(h) == k  # 1 for >= 1080: no upscale (the adapter refuses those before the GPU)


@pytest.mark.parametrize("h", [0, -1])
def test_rule_scale_rejects_nonpositive(h):
    from videosvc.processing import rule_scale
    with pytest.raises(ValueError):
        rule_scale(h)


def test_restore_must_keep_dimensions(env):
    cfg, src, job, tmp = env
    r = Rec(tmp)
    r.small = r.big  # restorer returns a 2x video
    with pytest.raises(MediaError) as e:
        RealProcessingAdapter(cfg, r, r, r).run(src, "restore", job, lambda s: None)
    assert e.value.outcome == "verify_failed" and published(job) == []


@pytest.mark.parametrize("dur", ["nan", "inf", "0", "-1", None])
def test_non_finite_or_nonpositive_duration_is_invalid(env, monkeypatch, dur):
    from videosvc import processing
    cfg, src, _, _ = env
    real = processing.probe
    monkeypatch.setattr(processing, "probe", lambda c, p: {**real(c, p), "format": {"duration": dur}})
    with pytest.raises(MediaError) as e:
        processing.validate_video(cfg, src, real(cfg, src))
    assert e.value.outcome == "invalid_output"


def test_added_track_or_same_size_upscale_fails(env, tmp_path):
    from videosvc import processing
    cfg, src, _, _ = env
    ref = media.probe(cfg, src)
    assert processing.validate_video(cfg, src, ref)  # identical file passes as restore
    with pytest.raises(MediaError) as e:
        processing.validate_video(cfg, src, ref, to_1080p=True)
    assert e.value.outcome == "verify_failed"
    silent = tmp_path / "silent.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-an", "-c:v", "copy", str(silent)], check=True)
    with pytest.raises(MediaError) as e:  # backend removed audio
        processing.validate_video(cfg, silent, ref)
    assert e.value.outcome == "verify_failed"


def test_session_exit_error_prevents_publish(env):
    r, out, _ = run(env, "restore", exit_fail=True)
    assert isinstance(out, RuntimeError) and r.ev == ["enter", "restore", "exit"] and published(env[2]) == []


def test_conflict_is_not_overwritten_and_skips_gpu(env):
    env[2].mkdir()
    (env[2] / "a-U.mp4").write_bytes(b"precious")
    r, out, _ = run(env, "restore")
    assert out.outcome == "output_conflict" and r.ev == []
    assert (env[2] / "a-U.mp4").read_bytes() == b"precious"


def test_gpu_session_failure_runs_no_backend(env):
    r, out, _ = run(env, "both", session_fail=True)
    assert isinstance(out, RuntimeError) and r.ev == [] and published(env[2]) == []


def test_non_faststart_output_is_remuxed_before_publish(env):
    r, out, _ = run(env, "restore", faststart=False)
    assert media.fast_start(media.atoms(out)) and published(env[2]) == ["a-U.mp4"]


def test_production_defaults_fail_visibly(env):
    cfg, src, job, _ = env
    with pytest.raises(NotConfigured) as e:
        RealProcessingAdapter(cfg).run(src, "both", job, lambda s: None)
    assert e.value.outcome == "not_configured" and published(job) == []


def test_mode_selection_is_strict_and_defaults_fake(tmp_path):
    cfg = Config(database_url="unused", roots={}, work_dir=tmp_path)
    assert isinstance(build_adapter(cfg), FakeAdapter)
    assert isinstance(build_adapter(Config(database_url="unused", roots={}, work_dir=tmp_path, processing="real")),
                      RealProcessingAdapter)
    with pytest.raises(ValueError):
        Config(database_url="unused", roots={}, work_dir=tmp_path, processing="true")
