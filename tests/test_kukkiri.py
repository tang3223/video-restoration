"""Kukkiri adapter tests: fake modules only, no real model, GPU or inference."""
import shutil
import subprocess
import sys
import types

import pytest

from videosvc import scan as scanmod
from videosvc.config import Config
from videosvc.kukkiri import NAMES, KukkiriDetector, build_detector
from videosvc.scan import UnavailableDetector

IMPORTS = {n: "fake_kk" for n in NAMES}


class Det:
    def __init__(self, label):
        self.label = label


class Img(int):
    shape = (640, 640, 3)  # stands in for an ndarray; int value = frame index


def install(monkeypatch, result=None, fail_init=False, imread_none=False):
    """Register fake `fake_kk` and `cv2` modules; returns a call log."""
    log = {"init": 0, "calls": []}
    m = types.ModuleType("fake_kk")
    m.gate = m  # "gate" is the module itself
    m.GATE_THRESHOLD, m.LABEL_MOSAIC, m.GATE_BATCH = 0.5, 1, 32
    m.default_dir = lambda v: f"dir-{v}"
    m.detector_checkpoint = lambda d: f"ckpt:{d}"
    m.detector_size = lambda v: "small"
    m.RFDETRSize = lambda s: f"size:{s}"
    m.pick = lambda: types.SimpleNamespace(value="cuda")

    class CensorDetector:
        def __init__(self, ckpt, size, threshold, device):
            if fail_init:
                raise RuntimeError("cuda out of memory")
            log["init"] += 1
            log["args"] = (ckpt, size, threshold, device)

        def detect_frames_fast(self, frames, batch_size=16):
            log["calls"].append((len(frames), batch_size))
            if isinstance(result, Exception):
                raise result
            return [[Det(x) for x in result] for _ in frames] if result is not None else [[] for _ in frames]

    m.CensorDetector = CensorDetector
    cv2 = types.ModuleType("cv2")
    cv2.imread = lambda p: None if imread_none else Img(0)
    monkeypatch.setitem(sys.modules, "fake_kk", m)
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    return log


def test_default_off_and_gate(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    root.chmod(0o555)
    try:
        def mk(**kw):
            return Config(database_url="postgresql://x", roots={"r": root}, work_dir=tmp_path / "w", **kw)

        d = build_detector(mk())
        assert isinstance(d, UnavailableDetector) and not d.available and "VS_KUKKIRI_ENABLED" in d.reason
        with pytest.raises(ValueError, match="VS_GPU_SESSION_ACTIVE"):  # enabled without the gate: refuse
            mk(kukkiri_enabled=True, kukkiri_imports=IMPORTS)
        with pytest.raises(ValueError, match="VS_KUKKIRI_IMPORTS"):
            mk(kukkiri_enabled=True, gpu_session_active=True)
        assert mk(gpu_session_active=True).kukkiri_enabled is False  # gate alone enables nothing
        ok = build_detector(mk(kukkiri_enabled=True, gpu_session_active=True, kukkiri_imports=IMPORTS))
        assert isinstance(ok, KukkiriDetector) and not ok.available
    finally:
        root.chmod(0o755)


def test_lazy_init_once_and_mosaic_mapping(monkeypatch, tmp_path):
    log = install(monkeypatch, result=[0, 1])
    d = KukkiriDetector(IMPORTS)
    assert log["init"] == 0 and not d.available  # constructing does not load the model
    d.prepare()
    d.prepare()  # reused, not re-created
    assert log["init"] == 1 and d.available and d.reason is None
    assert log["args"] == ("ckpt:dir-v4", "size:small", 0.5, "cuda")
    f = tmp_path / "f.png"
    assert d.detect(f) is True and log["calls"] == [(1, 32)]  # batch_size is gate.GATE_BATCH, not len(images)


def test_no_mosaic_label_and_empty(monkeypatch, tmp_path):
    for res in ([0], []):
        install(monkeypatch, result=res)
        d = KukkiriDetector(IMPORTS)
        d.prepare()
        assert d.detect(tmp_path / "f.png") is False


def test_init_error_fails_closed(monkeypatch, tmp_path):
    install(monkeypatch, fail_init=True)
    d = KukkiriDetector(IMPORTS)
    d.prepare()
    assert not d.available and "cuda out of memory" in d.reason
    with pytest.raises(RuntimeError):
        d.detect(tmp_path / "f.png")


def test_missing_module_fails_closed():
    d = KukkiriDetector({n: "no_such_kukkiri_module_xyz" for n in NAMES})
    d.prepare()
    assert not d.available and "init failed" in d.reason


@pytest.mark.parametrize("kw", [{"result": RuntimeError("boom")}, {"imread_none": True}])
def test_inference_and_decode_errors_raise(monkeypatch, tmp_path, kw):
    install(monkeypatch, **kw)
    d = KukkiriDetector(IMPORTS)
    d.prepare()
    with pytest.raises(RuntimeError):
        d.detect(tmp_path / "f.png")


def test_wrong_result_shape_raises(monkeypatch, tmp_path):
    install(monkeypatch)
    d = KukkiriDetector(IMPORTS)
    d.prepare()
    d._model.detect_frames_fast = lambda frames, batch_size=16: []  # zero lists for one frame
    with pytest.raises(RuntimeError, match="shape"):
        d.detect(tmp_path / "f.png")


def scan_env(monkeypatch, tmp_path, **kw):
    """Fake kukkiri/cv2 + fake ffprobe/ffmpeg (frame file = its sample index). Returns (detector, src, log)."""
    log = install(monkeypatch, **kw)
    sys.modules["cv2"].imread = lambda p: Img(int(open(p).read()))  # "image" = frame index
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    monkeypatch.setattr(scanmod, "probe", lambda cfg, p: {
        "format": {"format_name": "mov,mp4", "duration": "10"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1, "height": 1}]})
    monkeypatch.setattr(scanmod, "classify", lambda info, p: "skip")
    n = iter(range(1000))

    def fake_run(argv, timeout):
        open(argv[-1], "w").write(str(next(n)))
        return ""

    monkeypatch.setattr(scanmod, "_run", fake_run)
    cfg = Config(database_url="postgresql://x", roots={}, work_dir=tmp_path / "w")
    d = KukkiriDetector(IMPORTS)
    d.prepare()
    return d, cfg, src, log


def frames_dir(tmp_path):
    t = tmp_path / "frames"
    t.mkdir()
    return t


def test_32_frame_scan_is_one_batch_and_maps_positives(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    hits = {3, 17, 31}
    d._model.detect_frames_fast = lambda imgs, batch_size=16: (
        log["calls"].append((len(imgs), batch_size)) or [[Det(1 if i in hits else 0)] for i in imgs])
    seen = []
    orig = d.detect_batch
    d.detect_batch = lambda fr: (seen.append([p.name for p in fr]), orig(fr))[1]
    tmp = frames_dir(tmp_path)
    r = scanmod.examine(cfg, d, src, tmp)
    assert log["calls"] == [(32, 32)] and len(seen) == 1 and len(seen[0]) == 32  # one model call, 32 frames
    assert (r["decoded"], r["positive"], r["errors"]) == (32, 3, []) and list(tmp.iterdir()) == []
    assert scanmod.judge(r, False)[0] == "detected"


def test_detect_batch_maps_bools_in_order(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    d._model.detect_frames_fast = lambda imgs, batch_size=16: [[Det(1 if i == 1 else 0)] for i in imgs]
    fs = []
    for i in range(3):
        fs.append(tmp_path / f"{i}.png")
        fs[-1].write_text(str(i))
    assert d.detect_batch(fs) == [False, True, False]


@pytest.mark.parametrize("bad", [[], [[]] * 31, [[]] * 33, None, "xx", [[]] * 31 + [None]])
def test_malformed_batch_output_is_inconclusive(monkeypatch, tmp_path, bad):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    d._model.detect_frames_fast = lambda imgs, batch_size=16: bad
    tmp = frames_dir(tmp_path)
    r = scanmod.examine(cfg, d, src, tmp)
    assert r["decoded"] == 32 and r["positive"] == 0 and r["errors"] and list(tmp.iterdir()) == []
    assert scanmod.judge(r, False)[0] == "inconclusive"


def test_batch_exception_or_decode_failure_is_inconclusive(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path, result=RuntimeError("cuda oom"))
    r = scanmod.examine(cfg, d, src, frames_dir(tmp_path))
    assert r["positive"] == 0 and "cuda oom" in r["errors"][0] and scanmod.judge(r, False)[0] == "inconclusive"


def test_malformed_batch_from_custom_detector_is_rejected(tmp_path):
    class Bad:
        name, available, reason = "bad", True, None
        detect_batch = staticmethod(lambda fr: [True] * (len(fr) - 1))  # wrong count must not count as hits

    r = {"positive": 0, "errors": []}
    f = tmp_path / "f.png"
    f.write_text("0")
    scanmod._classify(Bad(), [(0, f), (1, f)], r)
    assert r["positive"] == 0 and r["errors"] and not f.exists()
    r = {"positive": 0, "errors": []}
    f.write_text("0")
    Bad.detect_batch = staticmethod(lambda fr: [1])  # ints are not bools
    scanmod._classify(Bad(), [(0, f)], r)
    assert r["positive"] == 0 and r["errors"]


def test_uninitialized_or_unavailable_never_not_detected(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path, fail_init=True)
    for det in (d, UnavailableDetector()):
        r = scanmod.examine(cfg, det, src, tmp_path)
        assert r["decoded"] == 0 and r["errors"] and scanmod.judge(r, False)[0] == "inconclusive"
    with pytest.raises(RuntimeError):
        d.detect_batch([tmp_path / "x.png"])


def test_decode_gap_with_batch_keeps_exact_count(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    real = scanmod._run
    calls = []

    def flaky(argv, timeout):
        calls.append(1)
        if len(calls) == 6:
            raise scanmod.MediaError("decode failed", "tool_error")
        return real(argv, timeout)

    monkeypatch.setattr(scanmod, "_run", flaky)
    r = scanmod.examine(cfg, d, src, frames_dir(tmp_path))
    assert log["calls"] == [(31, 32)] and r["decoded"] == 31 and scanmod.judge(r, False)[0] == "inconclusive"  # short tail, same batch_size


def test_frame_extraction_uses_frame_vf(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    argvs = []
    real = scanmod._run
    monkeypatch.setattr(scanmod, "_run", lambda argv, t: (argvs.append(argv), real(argv, t))[1])
    scanmod.examine(cfg, d, src, frames_dir(tmp_path))
    assert len(argvs) == 32 and all(a[a.index("-vf") + 1] == scanmod.FRAME_VF for a in argvs)
    assert scanmod.BATCH_FRAMES == 32


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
@pytest.mark.parametrize("w,h,cw,ch", [
    (320, 240, 320, 240),    # smaller than 640 in both axes: not enlarged, only padded
    (480, 270, 480, 270),
    (640, 480, 640, 480),    # one axis exactly 640: unchanged
    (800, 320, 640, 256),    # wider than 640: shrunk to fit
    (320, 800, 256, 640),    # taller than 640: shrunk to fit
    (1280, 720, 640, 360),
])
def test_frame_vf_never_enlarges_and_stays_centered(tmp_path, w, h, cw, ch):  # R4a, real FFmpeg
    png, ff = tmp_path / "f.png", ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    subprocess.run([*ff, "-f", "lavfi", "-i", f"color=c=white:s={w}x{h}:d=1", "-frames:v", "1", "-vf", scanmod.FRAME_VF,
                    str(png)], check=True, timeout=60)
    gray = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(png), "-f", "rawvideo", "-pix_fmt", "gray",
                           "-"], check=True, capture_output=True, timeout=60).stdout
    assert len(gray) == 640 * 640  # the detector's fixed 640x640 tensor
    rows = [y for y in range(640) if max(gray[y * 640:(y + 1) * 640]) > 128]
    cols = [x for x in range(640) if max(gray[x::640]) > 128]
    got = (cols[-1] - cols[0] + 1, rows[-1] - rows[0] + 1)
    assert abs(got[0] - cw) <= 1 and abs(got[1] - ch) <= 1, got  # content size: shrunk at most, never enlarged
    assert abs(cols[0] - (640 - cw) // 2) <= 1 and abs(rows[0] - (640 - ch) // 2) <= 1  # centered


@pytest.mark.parametrize("label", ["1", True, 1.0, -1, None])
def test_malformed_label_raises_not_no_mosaic(monkeypatch, tmp_path, label):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    d._model.detect_frames_fast = lambda imgs, batch_size=16: [[Det(0)] if i else [Det(label)] for i in imgs]
    f = tmp_path / "0.png"
    f.write_text("0")
    with pytest.raises(RuntimeError, match="label"):
        d.detect_batch([f])
    d._model.detect_frames_fast = lambda imgs, batch_size=16: [[object()] for _ in imgs]  # no .label at all
    with pytest.raises(RuntimeError, match="label"):
        d.detect_batch([f])


def test_non_640_frame_raises(monkeypatch, tmp_path):
    d, cfg, src, log = scan_env(monkeypatch, tmp_path)
    sys.modules["cv2"].imread = lambda p: types.SimpleNamespace(shape=(480, 640, 3))
    f = tmp_path / "0.png"
    f.write_text("0")
    with pytest.raises(RuntimeError, match="640x640x3"):
        d.detect_batch([f])


def test_examine_inconclusive_when_init_failed(monkeypatch, tmp_path):
    """A failed init must yield no decoded frames and no positives, so the judged finding is inconclusive."""
    install(monkeypatch, fail_init=True)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    monkeypatch.setattr(scanmod, "probe", lambda cfg, p: {
        "format": {"format_name": "mov,mp4", "duration": "10"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1, "height": 1}]})
    monkeypatch.setattr(scanmod, "classify", lambda info, p: "skip")
    d = KukkiriDetector(IMPORTS)
    d.prepare()  # as run_scan_one does before examining
    r = scanmod.examine(None, d, src, tmp_path)
    assert r["decoded"] == 0 and r["positive"] == 0 and "init failed" in r["errors"][0]
    assert scanmod.judge(r, False)[0] == "inconclusive"
