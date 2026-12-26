"""HPPC-local transport + host broker tests with a fake broker socket / fake subprocess. No HPPC, GPU, sudo or ffmpeg needed."""
import hashlib
import importlib.util
import json
import math
import os
import re
import types
import shutil
import signal
import socket
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from videosvc.config import Config
from videosvc.hppc import HostOwnedSession, HppcBoth, HppcConfig, HppcRestorer, HppcUpscaler
from videosvc.media import MediaError
from videosvc.processing import NotConfigured, NotConfiguredBackend, build_adapter

SOCK = Path("/run/video-service/broker.sock")


def mkcfg(tmp_path):
    st = tmp_path / "staging"
    st.mkdir(exist_ok=True)
    return HppcConfig(SOCK, str(st))


class FakeBroker:
    """Stands in for the socket: records each request; `run` reply is `run_result`; plays the broker's file effects."""

    def __init__(self, cfg, run_result=None, no_reply_on=None):
        self.cfg, self.reqs, self.no_reply_on = cfg, [], no_reply_on
        self.run_result = run_result or {"ok": True}
        self.socks = []

    def __call__(self, path, timeout):
        assert path == str(SOCK) and timeout
        a, b = socket.socketpair()
        t = threading.Thread(target=self._serve, args=(b,))
        t.start()
        self.socks.append(t)
        return a

    def _serve(self, s):
        with s:
            req = json.loads(s.makefile().readline())
            self.reqs.append(req)
            d = Path(self.cfg.staging, req["job"])
            if req["cmd"] == "prepare":
                d.mkdir()
            elif req["cmd"] == "run":
                assert (d / "in.mp4").is_file() and req["version"] == 1
                if self.run_result.get("ok"):
                    (d / "out").mkdir()
                    (d / "out" / f"{req['ops'][-1]}.mp4").write_bytes(b"upscaled")
            elif req["cmd"] == "cleanup":
                shutil.rmtree(d)
            if req["cmd"] != self.no_reply_on:
                res = self.run_result if req["cmd"] == "run" else {"ok": True}
                s.sendall(json.dumps(res).encode() + b"\n")

    def cmds(self):
        for t in self.socks:
            t.join()
        return [r["cmd"] for r in self.reqs]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_one_host_run_ordered_local_copy_and_source_untouched(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"original")
    h, cfg = sha(src), mkcfg(tmp_path)
    f = FakeBroker(cfg)
    HppcUpscaler(cfg, f).upscale(src, tmp_path / "out.mp4", 100)
    assert f.cmds() == ["prepare", "run", "cleanup"]  # exactly one GPU-touching call
    run = f.reqs[1]
    assert set(run) == {"cmd", "version", "job", "ops"} and run["ops"] == ["upscale"]  # no paths/options
    assert (tmp_path / "out.mp4").read_bytes() == b"upscaled" and sha(src) == h
    assert not any(Path(cfg.staging).iterdir())  # cleaned


@pytest.mark.parametrize("res", [{"ok": False, "error": "wrapper exited 3"}, {"ok": False}])
def test_host_failure_no_download_but_cleanup(tmp_path, res):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, run_result=res)
    with pytest.raises(MediaError):
        HppcUpscaler(cfg, f).upscale(src, tmp_path / "o.mp4", 10)
    assert not (tmp_path / "o.mp4").exists() and f.cmds() == ["prepare", "run", "cleanup"]


def test_no_reply_to_run_never_cleans_under_a_running_wrapper(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, no_reply_on="run")
    with pytest.raises(MediaError) as e:
        HppcUpscaler(cfg, f).upscale(src, tmp_path / "o.mp4", 10)
    assert e.value.outcome == "upscale_failed" and f.cmds() == ["prepare", "run"]


def test_broker_down_fails_closed_without_copy(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)  # real connect to a nonexistent socket
    with pytest.raises(MediaError) as e:
        HppcUpscaler(cfg).upscale(src, tmp_path / "o.mp4", 10)
    assert e.value.outcome == "transport_failed" and not any(Path(cfg.staging).iterdir())


def test_symlink_source_is_refused_and_never_runs_gpu(tmp_path):
    (tmp_path / "real.mp4").write_bytes(b"x")
    (tmp_path / "a.mp4").symlink_to(tmp_path / "real.mp4")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg)
    with pytest.raises(MediaError):
        HppcUpscaler(cfg, f).upscale(tmp_path / "a.mp4", tmp_path / "o.mp4", 10)
    assert f.cmds() == ["prepare", "cleanup"]


def test_refuses_existing_destination(tmp_path):
    (tmp_path / "o.mp4").write_bytes(b"keep")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg)
    with pytest.raises(MediaError):
        HppcUpscaler(cfg, f).upscale(tmp_path / "a.mp4", tmp_path / "o.mp4", 10)
    assert f.cmds() == [] and (tmp_path / "o.mp4").read_bytes() == b"keep"


@pytest.mark.parametrize("kw", [dict(staging="/mnt/nas/x"), dict(staging="/a/../b"), dict(staging="/a;rm"),
                                dict(socket=Path("rel"))])
def test_config_validation(kw):
    with pytest.raises(ValueError):
        HppcConfig(**{**dict(socket=SOCK, staging="/var/lib/video-service/staging"), **kw})


def test_config_from_json_rejects_old_ssh_shape():
    assert HppcConfig.from_json('{"socket":"/run/x.sock","staging":"/var/s"}').staging == "/var/s"
    with pytest.raises(KeyError):
        HppcConfig.from_json('{"host":"a@b","key":"/k","known_hosts":"/h","staging":"/var/s"}')


def test_defaults_fail_closed_and_both_is_one_single_host_job(tmp_path):
    base = dict(database_url="u", roots={}, work_dir=tmp_path / "w", processing="real")
    assert isinstance(build_adapter(Config(**base)).upscaler, NotConfiguredBackend)
    cfg = mkcfg(tmp_path)
    a = build_adapter(Config(**base, hppc=cfg))
    assert isinstance(a.upscaler, HppcUpscaler) and isinstance(a.gpu, HostOwnedSession) and isinstance(a.both, HppcBoth)
    assert isinstance(a.restorer, HppcRestorer) and a.operations == {"restore", "upscale", "both"}
    assert build_adapter(Config(**base)).both is None  # unconfigured: backends fail closed with NotConfigured


def test_both_client_is_one_broker_job_with_the_chain(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"original")
    h, cfg = sha(src), mkcfg(tmp_path)
    f = FakeBroker(cfg, {"ok": True, "ops": ["restore", "upscale"], "output": "out/upscale.mp4", "restored": 5, "total": 341})
    assert HppcBoth(cfg, f).both(src, tmp_path / "o.mp4", 100) is True
    assert f.cmds() == ["prepare", "run", "cleanup"]  # one run = one wrapper = one lock
    assert f.reqs[1]["ops"] == ["restore", "upscale"] and (tmp_path / "o.mp4").read_bytes() == b"upscaled"
    assert sha(src) == h and not any(Path(cfg.staging).iterdir())


def test_both_client_restore_skip_downloads_upscaled_original(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"original")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, {"ok": True, "ops": ["restore", "upscale"], "output": "out/upscale.mp4", "restore_skipped": True})
    assert HppcBoth(cfg, f).both(src, tmp_path / "o.mp4", 100) is False
    assert f.cmds() == ["prepare", "run", "cleanup"] and (tmp_path / "o.mp4").read_bytes() == b"upscaled"


@pytest.mark.parametrize("res", [
    {"ok": True}, {"ok": True, "restored": 0, "total": 9}, {"ok": True, "restored": 10, "total": 9},
    {"ok": True, "restored": True, "total": 9}, {"ok": True, "restore_skipped": "yes"},
    {"ok": False, "error": "wrapper exited 3"}, {"ok": False, "skipped": True}])
def test_both_client_fails_closed_on_bad_evidence(tmp_path, res):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, res)
    with pytest.raises(MediaError):  # a skip flag only counts as the boolean true; a failed chain is never a skip
        HppcBoth(cfg, f).both(src, tmp_path / "o.mp4", 100)
    assert not (tmp_path / "o.mp4").exists() and f.cmds()[-1] == "cleanup"


def test_restore_client_requires_positive_counts_and_downloads(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"original")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, run_result={"ok": True, "restored": 5, "total": 341})
    assert HppcRestorer(cfg, f).restore(src, tmp_path / "r.mp4", 100) is True
    assert f.cmds() == ["prepare", "run", "cleanup"] and f.reqs[1]["ops"] == ["restore"]
    assert (tmp_path / "r.mp4").exists()


def test_restore_client_clean_zero_is_skipped_without_download(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, run_result={"ok": False, "skipped": True, "error": "nothing restored"})
    assert HppcRestorer(cfg, f).restore(src, tmp_path / "r.mp4", 10) is False
    assert not (tmp_path / "r.mp4").exists() and f.cmds() == ["prepare", "run", "cleanup"]


@pytest.mark.parametrize("res", [{"ok": True}, {"ok": True, "restored": 0, "total": 5},
                                 {"ok": True, "restored": 6, "total": 5}, {"ok": True, "restored": True, "total": 5},
                                 {"ok": True, "restored": "5", "total": 5}, {"ok": True, "restored": 1.0, "total": 5},
                                 {"ok": False, "error": "x"}])
def test_restore_client_fails_closed_on_bad_evidence(tmp_path, res):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, run_result=res)
    with pytest.raises(MediaError):
        HppcRestorer(cfg, f).restore(src, tmp_path / "r.mp4", 10)
    assert not (tmp_path / "r.mp4").exists()


# ---- broker ----
class FakePopen:
    """Stands in for the wrapper: records argv/kwargs, runs `behave(log_dir)` once, returns its stdout."""
    calls = []
    behave = None
    timeout_first = False
    rc = 0

    def __init__(self, argv, **kw):
        assert isinstance(argv, list) and not kw.get("shell")
        type(self).calls.append((argv, kw))
        self.pid, self.returncode, self.ran = 4242, None, False

    def communicate(self, timeout=None):
        if type(self).timeout_first and not self.ran:
            self.ran = True
            self.out = type(self).behave()
            type(self).timeout_first = False
            raise subprocess.TimeoutExpired("w", timeout)
        out = self.out if self.ran else type(self).behave()
        self.ran, self.returncode = True, type(self).rc
        return out, None


@pytest.fixture
def broker(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_GPU_USER", "svc")
    spec = importlib.util.spec_from_file_location(
        "broker", Path(__file__).parent.parent / "deploy/hppc/hppc_video_broker.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o755)
    host = tmp_path / "video-output"
    host.mkdir()
    monkeypatch.setattr(b, "STAGING", str(stage))
    monkeypatch.setattr(b, "OUT_ROOT", str(host))
    monkeypatch.setattr(b, "UPSCALE_BIN", "/fake/video-upscale")
    monkeypatch.setattr(b, "_service_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(b, "_media", lambda path: (640, 480, 10.0))  # real ffprobe is not available here
    monkeypatch.setattr(b.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: b.sigs.append(sig))
    b.sigs = []
    FakePopen.calls, FakePopen.timeout_first, FakePopen.rc = [], False, 0
    b.host = host

    def wrapper(files=("in_out.mp4",), name="upscale-0123abcd", say=True, extra=""):
        def go():
            f = host / name
            f.mkdir()
            for n in files:
                (f / n).write_bytes(b"up")
            return (f"noise\nOutput folder: {f}\n" if say else "noise\n") + extra
        FakePopen.behave = staticmethod(go)
    b.wrapper = wrapper
    wrapper()
    b.uid, b.gid = os.getuid(), os.getgid()
    return b


JOB = "ab" * 16


def manifest(**over):
    return json.dumps({"version": 1, "job": JOB, "ops": ["upscale"], **over})


@pytest.mark.parametrize("raw", [
    "not json", json.dumps([]), manifest(extra=1), manifest(version=2), manifest(job="../x"), manifest(job="AB" * 16),
    manifest(ops=["upscale", "restore"]), manifest(ops=["restore", "restore"]), manifest(ops=["upscale", "upscale"]),
    manifest(ops=["restore", "upscale", "upscale"]), manifest(ops=["restore", "upscale", "web"]), manifest(ops=["both"]),
    manifest(ops="upscale"), manifest(ops=[]), json.dumps({"version": 1, "job": JOB})])
def test_broker_rejects_bad_manifest(broker, raw):
    with pytest.raises(broker.Refused):
        broker.parse_manifest(raw)


def test_broker_accepts_single_ops_only(broker):
    assert broker.parse_manifest(manifest()) == (JOB, ("upscale",))
    assert broker.parse_manifest(manifest(ops=["restore"])) == (JOB, ("restore",))
    assert broker.parse_manifest(manifest(ops=["restore", "upscale"])) == (JOB, ("restore", "upscale"))  # the one-wrapper chain


def prep(b, data=b"src"):
    b.prepare(JOB, b.uid, b.gid)
    p = Path(b.STAGING, JOB, "in.mp4")
    p.write_bytes(data)
    return p


def test_shipped_broker_allows_singles_and_the_one_wrapper_chain(monkeypatch):
    monkeypatch.setenv("VS_GPU_USER", "svc")
    spec = importlib.util.spec_from_file_location("b2", Path(__file__).parent.parent / "deploy/hppc/hppc_video_broker.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    assert b.ALLOWED == {("upscale",), ("restore",), ("restore", "upscale")} and b.BOTH_BIN == "/usr/local/bin/video-both"
    assert b.SERVICE_USER == "svc" and b.OUT_ROOT == "/home/svc/video-output"
    assert b.RESTORE_BIN == "/usr/local/bin/kukkiri" and b.UPSCALE_BIN == "/usr/local/bin/video-upscale"
    assert b.STAGING == "/var/lib/video-service/staging"


def test_installer_syntax_dry_run_plan_has_no_sudoers():
    sh = Path(__file__).parent.parent / "deploy/hppc/install.sh"
    assert subprocess.run(["sh", "-n", str(sh)]).returncode == 0
    r = subprocess.run(["sh", str(sh), "--dry-run"], capture_output=True, text=True)  # needs no root, changes nothing
    assert r.returncode == 0 and "NOPASSWD" not in r.stdout and "visudo" not in r.stdout
    assert "hppc-video-broker.socket" in r.stdout and "no sudoers" in r.stdout
    assert "video-service-sock" in r.stdout and "10001" in r.stdout and "refuse" in r.stdout
    text = sh.read_text()
    assert "groupadd --system --gid" in text and "useradd --system --uid" in text and "/usr/sbin/nologin" in text
    assert "usermod" not in text and "groupmod" not in text and "userdel" not in text
    code = "\n".join(l for l in sh.read_text().splitlines() if not l.lstrip().startswith(("#", "echo")))
    assert "sudoers" not in code and "visudo" not in code and "NOPASSWD" not in code
    assert subprocess.run(["sh", str(sh), "--bogus"], capture_output=True).returncode == 2
    if os.geteuid() != 0:
        assert subprocess.run(["sh", str(sh)], capture_output=True).returncode == 1  # refuses before changing anything


def test_units_socket_only_uid_ownership():
    d = Path(__file__).parent.parent / "deploy/hppc/systemd"
    sock = (d / "hppc-video-broker.socket").read_text()
    svc = (d / "hppc-video-broker@.service").read_text()
    assert "ListenStream=/run/video-service/broker.sock" in sock and "SocketMode=0600" in sock
    assert "SocketUser=video-service-sock" in sock and "SocketGroup=video-service-sock" in sock and "Accept=yes" in sock
    assert "ExecStart=/usr/local/libexec/hppc-video-broker serve" in svc and "VS_BROKER_CLIENT_UID=10001" in svc
    assert "sudo" not in (sock + svc).replace("no sudo", "")


WRAPPER = Path(__file__).parent.parent / "deploy/hppc/hppc-video-gpu-wrapper"


def test_wrapper_1080p_mode_probes_unprivileged_before_lock_and_keeps_legacy_2x():
    text = WRAPPER.read_text()
    assert subprocess.run(["bash", "-n", str(WRAPPER)]).returncode == 0
    probe, lock = text.index("-enable_drefs 0"), text.index("flock -n 9")
    assert probe < lock and text.index('runuser -u "$VS_GPU_USER" -- /usr/bin/ffprobe') < lock
    assert "-protocol_whitelist file -f mov" in text and "$# -eq 2 && $1 == --1080p" in text and "ffmpeg" not in text
    branch = text.index("$job == video-upscale && $mode == 1080p")
    assert branch < text.index('plan_for "$input"', branch) < lock  # the pre-lock call site of the planning probe
    assert text.index('probe_dims "$input"; plan=2', branch) < lock  # legacy one-argument mode: one 2× pass
    assert "docker run" not in text and "docker exec" not in text and "Real-ESRGAN/inference" not in text and "realesrgan-cuda" not in text
    assert "trt=$home/trtvideo/.venv/bin" in text and "engines=$home/trt-engines" in text
    assert "edir=$engines/$model/${cw}x${ch}" in text and "weights=$home/Real-ESRGAN/weights" in text
    assert '"$trt/trtvideo" --engine "$edir/model.engine" --input "$cur" --output "$work/pass$n.mp4"' in text
    assert 'mv -T -- "$cur" "$output/${stem}_out.mp4"' in text
    assert "one-pass 1080p" not in text and text.count("trtvideo") >= 3


@pytest.mark.parametrize("dims", ["1920,1080", "1280,1080", "3840,2160", "1080,1920"])
def test_wrapper_1080p_rejects_tall_input_before_lock_or_gpu(tmp_path, dims):
    # Isolated copy: root check dropped, lock path redirected; every host-touching command is a fake that logs and fails.
    bin_, log = tmp_path / "bin", tmp_path / "calls"
    bin_.mkdir()
    src = WRAPPER.read_text()
    assert "[[ $EUID -eq 0 ]]" in src and "/run/lock/" in src
    wrapper = tmp_path / "video-upscale"
    wrapper.write_text(src.replace("[[ $EUID -eq 0 ]]", "true").replace("/run/lock/", f"{tmp_path}/"))
    for name in ("flock", "systemctl", "nvidia-smi", "curl", "python3"):
        (bin_ / name).write_text(f'#!/bin/sh\necho {name} >> "{log}"\nexit 99\n')
    (bin_ / "runuser").write_text(f'#!/bin/sh\necho probe >> "{log}"\necho "$FAKE_DIMS"\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    video = tmp_path / "in.mp4"
    video.write_bytes(b"x")
    gpu_env = tmp_path / "gpu.env"
    gpu_env.write_text("VS_GPU_USER=svc\n")
    r = subprocess.run(["bash", str(wrapper), "--1080p", str(video)], capture_output=True, text=True,
                       env={"PATH": f"{bin_}:/usr/bin:/bin", "FAKE_DIMS": dims, "VS_GPU_ENV": str(gpu_env)})
    assert r.returncode == 2 and "already 1080p or taller" in r.stderr
    assert log.read_text().split() == ["probe"]  # no lock, systemctl, GPU query, or scale helper
    assert not (tmp_path / "kukkiri-hyperqwen.lock").exists()


PLAN_CASES = [(1280, 720, "2"), (960, 540, "2"), (640, 480, "4"), (854, 480, "4"), (640, 360, "4"), (480, 270, "4"),
              (320, 240, "4 2"), (1920, 1079, "2"), (4, 3, "4 4 4 4 2"), (1, 1, "4 4 4 4 4 2"), (100, 67, "4 4 2")]


@pytest.mark.parametrize("w,h,plan", PLAN_CASES)
def test_wrapper_plan_is_r4a_lowest_integer_scale(w, h, plan):
    from videosvc.processing import rule_scale
    code = re.search(r"python3 -I -c '(.*?)' \"\$w\" \"\$h\"", WRAPPER.read_text(), re.S).group(1)
    r = subprocess.run(["python3", "-I", "-c", code, str(w), str(h)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == plan + "\n"
    assert re.fullmatch(r"[24]( [24]){0,5}", plan)  # the shape the wrapper accepts
    k = math.prod(map(int, plan.split()))
    assert k == rule_scale(h) and h * k >= 1080 and h * k // 2 < 1080  # no smaller power of 2 suffices


def test_run_success_contract(broker):
    p = prep(broker)
    before = p.stat()
    assert broker.run(JOB, ("upscale",), broker.uid, broker.gid) == {"ok": True, "ops": ["upscale"], "output": "out/upscale.mp4"}
    argv, kw = FakePopen.calls[0]
    assert argv[0] == "/fake/video-upscale" and argv[1] == "--1080p" and len(argv) == 3 and argv[2] != str(p) and argv[2].endswith("/in.mp4") and "-o" not in argv and len(FakePopen.calls) == 1
    assert kw["cwd"] == "/" and kw["start_new_session"] and not kw.get("shell") and "PATH" in kw["env"]
    out = Path(broker.STAGING, JOB, "out", "upscale.mp4")
    assert out.read_bytes() == b"up" and out.stat().st_nlink == 1 and not out.parent.joinpath(".tmp").exists()
    assert p.read_bytes() == b"src" and p.stat().st_mtime_ns == before.st_mtime_ns
    assert list(broker.host.iterdir()) == []  # generated folder removed


@pytest.mark.parametrize("kw", [
    dict(files=()), dict(files=("in_out.mp4", "x.mp4")), dict(files=("other_out.mp4",)), dict(files=("in_out.mkv",)),
    dict(say=False), dict(name="upscale-XYZ"), dict(name="upscale-0123abcde"), dict(extra="Output folder: /tmp/x\n"),
    dict(extra="Output folder: /home/svc/video-output/upscale-00000000\n")])
def test_run_bad_output_rejected_and_cleaned(broker, kw):
    prep(broker)
    broker.wrapper(**kw)
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert not Path(broker.STAGING, JOB, "out", "upscale.mp4").exists()
    unreported = kw.get("say") is False or "extra" in kw or "name" in kw  # untrusted folder line: nothing safe to delete
    assert unreported or list(broker.host.iterdir()) == []


def test_run_traversal_path_in_log_not_followed(broker):
    prep(broker)
    victim = broker.host.parent / "victim"
    victim.mkdir()
    (victim / "keep").write_text("k")
    FakePopen.behave = staticmethod(lambda: f"Output folder: {broker.host}/../victim\n")
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert (victim / "keep").exists()


def test_run_symlink_folder_and_symlink_file_rejected(broker, tmp_path):
    prep(broker)
    target = tmp_path / "target"
    target.mkdir()
    (target / "in_out.mp4").write_bytes(b"x")

    def link_dir():
        (broker.host / "upscale-0123abcd").symlink_to(target)
        return f"Output folder: {broker.host}/upscale-0123abcd\n"
    FakePopen.behave = staticmethod(link_dir)
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert (target / "in_out.mp4").exists()
    (broker.host / "upscale-0123abcd").unlink()

    def link_file():
        f = broker.host / "upscale-0123abcd"
        f.mkdir()
        (f / "in_out.mp4").symlink_to(target / "in_out.mp4")
        return f"Output folder: {f}\n"
    FakePopen.behave = staticmethod(link_file)
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert (target / "in_out.mp4").exists() and list(broker.host.iterdir()) == []


def test_run_hardlink_empty_and_foreign_owner_rejected(broker, tmp_path):
    prep(broker)

    def hard():
        f = broker.host / "upscale-0123abcd"
        f.mkdir()
        (tmp_path / "o").write_bytes(b"x")
        os.link(tmp_path / "o", f / "in_out.mp4")
        return f"Output folder: {f}\n"
    FakePopen.behave = staticmethod(hard)
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert list(broker.host.iterdir()) == [] and (tmp_path / "o").exists()
    broker.wrapper()
    (broker.host).chmod(0o755)
    (broker._service_ids) and setattr(broker, "_service_ids", lambda: (os.getuid() + 1, os.getgid()))
    with pytest.raises(broker.Refused):  # folder owned by someone other than the service user
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert [p.name for p in broker.host.iterdir()] == ["upscale-0123abcd"]  # not ours to delete


def test_run_empty_output_rejected(broker):
    prep(broker)

    def empty():
        f = broker.host / "upscale-0123abcd"
        f.mkdir()
        (f / "in_out.mp4").write_bytes(b"")
        return f"Output folder: {f}\n"
    FakePopen.behave = staticmethod(empty)
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert list(broker.host.iterdir()) == []


def test_run_wrapper_failure_cleans_folder(broker):
    prep(broker)
    FakePopen.rc = 3
    with pytest.raises(broker.Refused, match="exited 3"):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert list(broker.host.iterdir()) == [] and not Path(broker.STAGING, JOB, "out", "upscale.mp4").exists()


def test_run_timeout_terminates_then_cleans_after_exit(broker):
    prep(broker)
    FakePopen.timeout_first = True
    with pytest.raises(broker.Refused, match="timed out"):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert broker.sigs == [signal.SIGTERM] and list(broker.host.iterdir()) == []


def test_run_wrapper_reads_private_snapshot_not_client_file(broker):
    p = prep(broker)
    inner = FakePopen.behave

    def mutate():
        p.write_bytes(b"changed!")
        return inner()
    FakePopen.behave = staticmethod(mutate)
    assert broker.run(JOB, ("upscale",), broker.uid, broker.gid)["ok"]
    argv = FakePopen.calls[0][0]
    source_arg = argv[2] if argv[1] == "--1080p" else argv[1]
    assert source_arg != str(p) and os.path.dirname(os.path.dirname(source_arg)) == broker.STAGING
    assert [n for n in os.listdir(broker.STAGING) if n.startswith(".in-")] == []  # snapshot removed


def test_run_no_clobber_and_private_staging(broker):
    prep(broker)
    Path(broker.STAGING, JOB, "out").mkdir()
    with pytest.raises(OSError):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert list(broker.host.iterdir()) == []
    Path(broker.STAGING).chmod(0o777)  # group/other-writable staging root is refused before any wrapper run
    FakePopen.calls.clear()
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert FakePopen.calls == []


# ---- broker: restore-only ----
def restore_wrapper(b, log="done: {out} (5 of 341 frames restored, 6 s)\n", files=("restored.mp4",), data=b"restored"):
    """FakePopen stand-in for kukkiri: writes the file(s) at the -o path's dir and prints `log` with {out} filled."""
    def go():
        argv = FakePopen.calls[-1][0]
        out = argv[argv.index("-o") + 1]
        for n in files:
            Path(os.path.dirname(out), n).write_bytes(data)
        return "noise\n" + log.format(out=out)
    FakePopen.behave = staticmethod(go)


def do_restore(b):
    return b.run(JOB, ("restore",), b.uid, b.gid)


def test_restore_success_contract(broker):
    p = prep(broker)
    restore_wrapper(broker)
    assert do_restore(broker) == {"ok": True, "ops": ["restore"], "output": "out/restore.mp4", "restored": 5, "total": 341}
    argv, kw = FakePopen.calls[0]
    work = os.path.dirname(argv[-1])
    assert argv[:2] == ["/usr/local/bin/kukkiri", "restore"] and argv[2] != str(p) and argv[2].endswith("/in.mp4") and argv[3] == "-o" and len(argv) == 5
    assert os.path.dirname(work) == broker.STAGING and os.path.basename(argv[-1]) == "restored.mp4"
    assert kw["cwd"] == "/" and kw["start_new_session"] and not kw.get("shell") and len(FakePopen.calls) == 1
    out = Path(broker.STAGING, JOB, "out", "restore.mp4")
    assert out.read_bytes() == b"restored" and out.stat().st_nlink == 1 and p.read_bytes() == b"src"
    assert not os.path.exists(work)  # scratch removed


@pytest.mark.parametrize("log", [
    "",  # no record: failure
    "done: {out} (0 of 341 frames restored, 6 s)\n",  # clean zero: skipped
])
def test_restore_clean_zero_or_missing_record_is_not_a_result(broker, log):
    prep(broker)
    restore_wrapper(broker, log=log)
    with pytest.raises(broker.Refused) as e:
        do_restore(broker)
    assert isinstance(e.value, broker.Skipped) == bool(log)
    assert not Path(broker.STAGING, JOB, "out", "restore.mp4").exists()


@pytest.mark.parametrize("log", [
    "done: {out} (5 of 341 frames restored, 6 s)\ndone: {out} (5 of 341 frames restored, 6 s)\n",  # two records
    "done: /tmp/other.mp4 (5 of 341 frames restored, 6 s)\n",  # wrong output path
    "done: {out}x (5 of 341 frames restored, 6 s)\n",
    "done: {out} (6 of 5 frames restored, 6 s)\n",  # restored > total
    "done: {out} (0 of 0 frames restored, 6 s)\n",  # no frames at all
    "done: {out} (-1 of 5 frames restored, 6 s)\n",
    "done: {out} (5 of 341 frames restored)\n",
    "done: {out} (5 of 341 frames restored, 6 s) trailing\n",
    "done: {out} (５ of 341 frames restored, 6 s)\n",  # non-ASCII digit
    "done: {out} (5 of 341 frames restored, 6 s)\ndone: nonsense\n",  # any extra done: line fails closed
    " done: {out} (5 of 341 frames restored, 6 s)\n",  # not anchored
    "xdone: {out} (5 of 341 frames restored, 6 s)\n",
    "error done: {out} (5 of 341 frames restored, 6 s)\n",
    "done: {out} (9999999999 of 9999999999 frames restored, 6 s)\n"])
def test_restore_bad_done_record_fails_closed(broker, log):
    prep(broker)
    restore_wrapper(broker, log=log)
    with pytest.raises(broker.Refused) as e:
        do_restore(broker)
    assert not isinstance(e.value, broker.Skipped)
    assert not Path(broker.STAGING, JOB, "out", "restore.mp4").exists()
    assert [n for n in os.listdir(broker.STAGING) if n.startswith(".restore-")] == []


ALR = "skipped: already uncensored or restored (already remastered: mosaic on 0.9% of 20282 keyframes, genital on 6.1%). Use --skip-check to restore anyway.\n"
NOT = "skipped: nothing to restore (nothing to remaster: mosaic on 0.0% of 20282 keyframes, genital on 0.2%). Use --skip-check to restore anyway.\n"
REC = "Starting HyperQwen again…\nHyperQwen is ready.\n"
DONE5 = "done: {out} (5 of 341 frames restored, 6 s)\n"


@pytest.mark.parametrize("log,files,rc,skipped", [
    (ALR + REC, (), 2, True),
    (NOT + REC, (), 2, True),
    (ALR.replace("0.9%", "0.95%") + REC, (), 2, False),  # malformed
    (ALR.replace(" Use", "") + REC, (), 2, False),
    (" " + ALR + REC, (), 2, False),  # not anchored
    (ALR + NOT + REC, (), 2, False),  # ambiguous
    (ALR.replace("restored (already", "restored (nothing to remaster") + REC, (), 2, False),  # mismatched gate
    (NOT.replace("mosaic on 0.0% of 20282 keyframes, genital on 0.2%", "no mosaic found") + REC, (), 2, False),  # arbitrary text
    (NOT.replace("20282", "1" * 10) + REC, (), 2, False),  # unbounded count
    (NOT.replace("0.0%", "1000.0%") + REC, (), 2, False),
    (ALR, (), 2, False),  # no recovery
    (ALR + "HyperQwen is ready.\n", (), 2, False),  # missing Starting line
    (ALR + "Starting HyperQwen again…\n", (), 2, False),
    (ALR + "Starting HyperQwen again…\nnoise\nHyperQwen is ready.\n", (), 2, False),  # not the final two lines
    (ALR + "HyperQwen is ready.\nstray\n", (), 2, False),  # ready is not final
    (ALR + "HyperQwen is ready. \n", (), 2, False),
    (ALR + REC, ("restored.mp4",), 2, False),  # output present
    (ALR + DONE5 + REC, (), 2, False),  # conflicting done
    (ALR + REC, (), 1, False),  # unrelated exits
    (ALR + REC, (), 3, False),
])
def test_restore_preflight_skip_needs_exit2_one_line_recovery_no_output(broker, log, files, rc, skipped):
    prep(broker)
    restore_wrapper(broker, log=log, files=files)
    FakePopen.rc = rc
    with pytest.raises(broker.Refused) as e:
        do_restore(broker)
    assert isinstance(e.value, broker.Skipped) == skipped
    assert not Path(broker.STAGING, JOB, "out", "restore.mp4").exists()
    assert [n for n in os.listdir(broker.STAGING) if n.startswith(".restore-")] == []


def test_restore_work_dir_perms_and_service_owned_output(broker, monkeypatch):
    prep(broker)
    inner_seen = {}
    restore_wrapper(broker)
    inner = FakePopen.behave

    def go():
        w = os.path.dirname(FakePopen.calls[-1][0][-1])
        st = os.lstat(w)
        inner_seen.update(mode=st.st_mode & 0o7777, uid=st.st_uid, gid=st.st_gid, empty=os.listdir(w) == [])
        return inner()
    FakePopen.behave = staticmethod(go)
    gid = os.getgid()
    monkeypatch.setattr(broker, "_service_ids", lambda: (os.getuid(), gid))
    assert do_restore(broker)["ok"]
    assert inner_seen == dict(mode=0o730, uid=os.geteuid(), gid=gid, empty=True)
    # backend output owned by someone other than the service user is rejected
    monkeypatch.setattr(broker, "_service_ids", lambda: (os.getuid() + 1, gid))
    with pytest.raises(broker.Refused, match="service user"):
        do_restore(broker)
    assert [n for n in os.listdir(broker.STAGING) if n.startswith(".restore-")] == []


def test_restore_wrapper_failure_timeout_and_mutation(broker):
    p = prep(broker)
    restore_wrapper(broker)
    FakePopen.rc = 3
    with pytest.raises(broker.Refused, match="exited 3"):  # rc != 0 even with a good done record
        do_restore(broker)
    FakePopen.rc, FakePopen.timeout_first = 0, True
    with pytest.raises(broker.Refused, match="timed out"):
        do_restore(broker)
    assert broker.sigs == [signal.SIGTERM]
    inner = FakePopen.behave

    def mutate():
        p.write_bytes(b"changed!")
        return inner()
    FakePopen.behave = staticmethod(mutate)
    shutil.rmtree(Path(broker.STAGING, JOB, "out"), ignore_errors=True)
    assert do_restore(broker)["ok"]  # mutation after snapshot is not seen
    assert [n for n in os.listdir(broker.STAGING) if n.startswith((".restore-", ".in-"))] == []


@pytest.mark.parametrize("kw", [dict(files=()), dict(files=("restored.mp4", "extra.mp4")), dict(data=b"")])
def test_restore_bad_output_file_rejected(broker, kw):
    prep(broker)
    restore_wrapper(broker, **kw)
    with pytest.raises(broker.Refused):
        do_restore(broker)
    assert not Path(broker.STAGING, JOB, "out", "restore.mp4").exists()
    assert [n for n in os.listdir(broker.STAGING) if n.startswith(".restore-")] == []


def test_restore_symlink_output_rejected(broker, tmp_path):
    prep(broker)
    target = tmp_path / "secret"
    target.write_bytes(b"s")

    def go():
        out = FakePopen.calls[-1][0][-1]
        os.symlink(target, out)
        return f"done: {out} (5 of 341 frames restored, 6 s)\n"
    FakePopen.behave = staticmethod(go)
    with pytest.raises(broker.Refused):
        do_restore(broker)
    assert target.read_bytes() == b"s" and not Path(broker.STAGING, JOB, "out", "restore.mp4").exists()


def test_broker_path_limits(broker, tmp_path):
    with pytest.raises(broker.Refused):  # job dir absent
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    outside = tmp_path / "outside"
    outside.mkdir()
    Path(broker.STAGING, JOB).symlink_to(outside)  # symlinked job dir
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    with pytest.raises(broker.Refused):
        broker.cleanup(JOB, broker.uid)
    assert outside.exists()
    Path(broker.STAGING, JOB).unlink()
    p = prep(broker)
    p.unlink()
    target = tmp_path / "secret"
    target.write_bytes(b"s")
    p.symlink_to(target)  # symlinked input
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    with pytest.raises(broker.Refused):
        broker.prepare("../escape", broker.uid, broker.gid)


def test_broker_main_refuses_non_root_and_unknown_usage(broker, capsys):
    for a in (["b", "run"], ["b", "prepare", JOB], ["b", "cleanup", JOB], ["b", "serve", "x"]):
        assert broker.main(a) == 1  # no sudo CLI interface any more
    assert broker.main(["b", "bash", "-c", "id"]) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ok"] is False


def test_restore_cr_delimited_progress_positive_and_zero(broker):
    prep(broker)
    restore_wrapper(broker, log="frame 1/341\rframe 2/341\rdone: {out} (5 of 341 frames restored, 6 s)\r\n")
    assert do_restore(broker)["restored"] == 5
    cleanup_out = Path(broker.STAGING, JOB, "out")
    shutil.rmtree(cleanup_out)
    restore_wrapper(broker, log="frame 1/341\rdone: {out} (0 of 341 frames restored, 6 s)\r\n")
    with pytest.raises(broker.Skipped):
        do_restore(broker)


@pytest.mark.parametrize("src,out", [((640, 480, 10.0), (320, 240, 10.0)),  # dimensions changed
                                     ((640, 480, 10.0), (640, 480, 11.0)),  # duration drift > 1%/0.5 s
                                     ((640, 480, 10.0), (640, 480, float("nan"))),
                                     ((640, 480, 10.0), (640, 480, 0.0))])
def test_restore_output_validation_rejects(broker, monkeypatch, src, out):
    prep(broker)
    restore_wrapper(broker)
    monkeypatch.setattr(broker, "_media", lambda p: src if p.endswith("in.mp4") else out)
    with pytest.raises(broker.Refused):
        do_restore(broker)
    assert not Path(broker.STAGING, JOB, "out", "restore.mp4").exists()


def test_ffprobe_runs_unprivileged_local_only(monkeypatch):
    spec = importlib.util.spec_from_file_location("b_probe", Path(__file__).parent.parent / "deploy/hppc/hppc_video_broker.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, **kw)
        return types.SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "video", "width": 2, "height": 2}],
                                                         "format": {"duration": "1"}}))
    monkeypatch.setattr(b, "_service_ids", lambda: (4242, 4243))
    monkeypatch.setattr(b.subprocess, "run", fake_run)
    assert b._media("/x/in.mp4") == (2, 2, 1.0)
    a = seen["argv"]
    assert a[a.index("-protocol_whitelist") + 1] == "file" and a[a.index("-enable_drefs") + 1] == "0" and a[-2:] == ["-i", "/x/in.mp4"]
    assert (seen["user"], seen["group"], seen["extra_groups"]) == (4242, 4243, [])


def test_stop_timeout_covers_wrapper_recovery():
    """Stop sends SIGTERM to the broker, which forwards it and waits up to GRACE for the wrapper's Qwen recovery."""
    spec = importlib.util.spec_from_file_location("b_stop", Path(__file__).parent.parent / "deploy/hppc/hppc_video_broker.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    svc = (Path(__file__).parent.parent / "deploy/hppc/systemd/hppc-video-broker@.service").read_text()
    stop = int(re.search(r"^TimeoutStopSec=(\d+)$", svc, re.M).group(1))
    assert stop >= b.GRACE + 60


def test_media_probe_failure_refuses():
    spec = importlib.util.spec_from_file_location("b2", Path(__file__).parent.parent / "deploy/hppc/hppc_video_broker.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)  # unpatched module: real _media
    with pytest.raises(b.Refused):  # unprobeable/no-video file
        b._media("/nonexistent.mp4")


def test_capabilities_show_all_three_ai_operations(tmp_path):
    from fastapi.testclient import TestClient
    from videosvc.api import create_app
    cfg = Config(database_url="u", roots={}, work_dir=tmp_path / "w", processing="real", hppc=mkcfg(tmp_path))
    caps = TestClient(create_app(cfg, run_worker=False)).get("/capabilities").json()
    assert caps["operations"] == ["both", "restore", "upscale", "web"] and caps["disabled_operations"] == []


def test_serve_peer_check_and_request_dispatch(broker, monkeypatch):
    a, b = socket.socketpair()  # peer uid == our uid
    monkeypatch.setenv("VS_BROKER_CLIENT_UID", str(os.getuid()))
    if os.getuid() != 0:
        assert broker._peer(a.fileno()) == (os.getuid(), os.getgid())
    monkeypatch.setenv("VS_BROKER_CLIENT_UID", str(os.getuid() + 1))
    with pytest.raises(broker.Refused):
        broker._peer(a.fileno())
    for bad in ("", "x", "0"):
        monkeypatch.setenv("VS_BROKER_CLIENT_UID", bad)
        with pytest.raises(broker.Refused):
            broker._peer(a.fileno())


def test_serve_handle_runs_prepare_run_cleanup_and_rejects_the_rest(broker):
    u, g = broker.uid, broker.gid
    assert broker.handle(json.dumps({"cmd": "prepare", "job": JOB}), u, g) == {"ok": True}
    Path(broker.STAGING, JOB, "in.mp4").write_bytes(b"src")
    res = broker.handle(json.dumps({"cmd": "run", "version": 1, "job": JOB, "ops": ["upscale"]}), u, g)
    assert res["ok"] is True and Path(broker.STAGING, JOB, "out", "upscale.mp4").is_file()
    assert len(FakePopen.calls) == 1 and FakePopen.calls[0][0][0] == "/fake/video-upscale"
    assert broker.handle(json.dumps({"cmd": "cleanup", "job": JOB}), u, g) == {"ok": True}
    for raw in ("nope", "[]", "{}", json.dumps({"cmd": "bash", "job": JOB}),
                json.dumps({"cmd": "prepare", "job": JOB, "path": "/etc"}),
                json.dumps({"cmd": "prepare", "job": "../x"}),
                json.dumps({"cmd": "run", "version": 1, "job": JOB, "ops": ["restore", "upscale"]})):  # both refused
        with pytest.raises(broker.Refused):
            broker.handle(raw, u, g)
    assert len(FakePopen.calls) == 1


def test_systemd_units_and_artifacts_are_locked_down():
    root = Path(__file__).parent.parent
    sock = (root / "deploy/hppc/systemd/hppc-video-broker.socket").read_text()
    svc = (root / "deploy/hppc/systemd/hppc-video-broker@.service").read_text()
    assert "SocketMode=0600" in sock and "SocketUser=video-service-sock" in sock and "Accept=yes" in sock
    assert "ExecStart=/usr/local/libexec/hppc-video-broker serve" in svc and "VS_BROKER_CLIENT_UID=10001" in svc
    assert "KillMode=mixed" in svc and "StandardInput=socket" in svc
    docker = (root / "Dockerfile").read_text()
    assert "USER 10001:10001" in docker and "nvidia" not in docker.lower() and "docker.sock" not in docker
    for f in ("deploy/hppc/video-service.env.example", "deploy/hppc/README.md"):
        t = (root / f).read_text()
        assert "BEGIN" not in t and "ssh" not in t.lower()


# ---- broker: untrusted-client races (symlink swaps, malicious trees) ----
def test_cleanup_removes_known_tree_only(broker):
    prep(broker)
    broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    broker.cleanup(JOB, broker.uid)
    assert not Path(broker.STAGING, JOB).exists()


def _victim(tmp_path):
    v = tmp_path / "victim"
    (v / "sub").mkdir(parents=True)
    (v / "sub" / "f").write_bytes(b"keep")
    return v


def test_cleanup_job_dir_swapped_for_symlink_never_followed(broker, tmp_path):
    prep(broker)
    v = _victim(tmp_path)
    j = Path(broker.STAGING, JOB)
    shutil.rmtree(j)
    j.symlink_to(v)  # the swap
    with pytest.raises(broker.Refused):
        broker.cleanup(JOB, broker.uid)
    assert (v / "sub" / "f").read_bytes() == b"keep"


@pytest.mark.parametrize("what", ["out_symlink", "in_symlink", "out_file_symlink", "in_dir", "unknown_dir", "unknown_symlink"])
def test_cleanup_malicious_entries_refused_without_touching_targets(broker, tmp_path, what):
    p = prep(broker)
    v = _victim(tmp_path)
    j = p.parent
    if what == "out_symlink":
        (j / "out").symlink_to(v)
    elif what == "in_symlink":
        p.unlink()
        p.symlink_to(v / "sub" / "f")
    elif what == "out_file_symlink":
        (j / "out").mkdir()
        (j / "out" / "restore.mp4").symlink_to(v)
    elif what == "in_dir":
        p.unlink()
        p.mkdir()
    elif what == "unknown_dir":
        shutil.copytree(v, j / "extra")
    else:
        (j / "extra").symlink_to(v)
    with pytest.raises((broker.Refused, OSError)):
        broker.cleanup(JOB, broker.uid)
    assert (v / "sub" / "f").read_bytes() == b"keep"  # victim never recursed into or removed


def test_cleanup_refuses_foreign_owned_job(broker):
    prep(broker)
    with pytest.raises(broker.Refused):
        broker.cleanup(JOB, broker.uid + 1)
    assert Path(broker.STAGING, JOB).exists()


def test_cleanup_does_not_use_rmtree(broker, monkeypatch):
    prep(broker)
    monkeypatch.setattr(broker.shutil, "rmtree", lambda *a, **k: pytest.fail("recursive delete"))
    broker.cleanup(JOB, broker.uid)


def test_run_refuses_fifo_and_hardlinked_input_without_blocking(broker, tmp_path):
    p = prep(broker)
    p.unlink()
    os.mkfifo(p)  # a blocking open would hang root
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    p.unlink()
    p.write_bytes(b"x")
    os.link(p, tmp_path / "alias")
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert not FakePopen.calls and [n for n in os.listdir(broker.STAGING) if n.startswith(".in-")] == []


def test_run_input_swapped_to_symlink_after_snapshot_is_not_read(broker, tmp_path):
    p = prep(broker, b"orig")
    secret = tmp_path / "secret"
    secret.write_bytes(b"s")
    seen = []
    inner = FakePopen.behave

    def swap():
        seen.append(Path(FakePopen.calls[-1][0][2 if FakePopen.calls[-1][0][1] == "--1080p" else 1]).read_bytes())
        p.unlink()
        p.symlink_to(secret)
        return inner()
    FakePopen.behave = staticmethod(swap)
    broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert seen == [b"orig"] and secret.read_bytes() == b"s"


# ---- broker: restore+upscale as ONE wrapper run (video-both) ----
SKIP = ("skipped: already uncensored or restored (already remastered: mosaic on 0.0% of 32 keyframes, genital on 0.0%). "
        "Use --skip-check to restore anyway.")


def both_wrapper(b, restore="ok", log=None, out_files=("restored_out.mp4",), rdir="both-0123abcd", say_restored=True,
                 done="done: {r} (5 of 341 frames restored, 6 s)", up="upscale-0123abcd"):
    """FakePopen stand-in for `video-both`: the restore folder + upscale folder the wrapper leaves for the broker."""
    def go():
        host, lines = b.host, ["noise"]
        r = host / rdir / "restored.mp4"
        if restore == "ok":
            r.parent.mkdir()
            r.write_bytes(b"restored")
            lines += [done.format(r=r)] + ([f"Restored: {r}"] if say_restored else [])
        elif restore == "skip":
            lines += [SKIP, "Restore skipped (nothing to restore); upscaling the original input."]
        f = host / up
        f.mkdir()
        for n in out_files:
            (f / n).write_bytes(b"up")
        lines += [f"Output folder: {f}"]
        return "\n".join(lines) + "\n" if log is None else log.format(r=r, f=f)
    FakePopen.behave = staticmethod(go)


def do_both(b):
    return b.run(JOB, ("restore", "upscale"), b.uid, b.gid)


def test_both_success_one_wrapper_validates_restore_and_upscale_from_one_log(broker, monkeypatch):
    p = prep(broker)
    both_wrapper(broker)
    seen = []
    monkeypatch.setattr(broker, "_media", lambda path: seen.append(path) or (640, 480, 10.0))
    res = do_both(broker)
    assert res == {"ok": True, "ops": ["restore", "upscale"], "output": "out/upscale.mp4", "restored": 5, "total": 341}
    argv, kw = FakePopen.calls[0]
    assert len(FakePopen.calls) == 1 and argv[0] == "/usr/local/bin/video-both" and len(argv) == 2  # ONE wrapper, input only
    assert argv[1] != str(p) and argv[1].endswith("/in.mp4") and kw["cwd"] == "/" and kw["start_new_session"] and not kw.get("shell")
    assert any(x.endswith("/both-0123abcd/restored.mp4") for x in seen)  # restore evidence: dims/duration checked on that file
    out = Path(broker.STAGING, JOB, "out")
    assert sorted(x.name for x in out.iterdir()) == ["upscale.mp4"]  # only the FINAL file is copied out
    assert (out / "upscale.mp4").read_bytes() == b"up" and (out / "upscale.mp4").stat().st_nlink == 1
    assert list(broker.host.iterdir()) == []  # restored folder and upscale folder both deleted


def test_both_restore_skip_upscales_original(broker):
    prep(broker)
    both_wrapper(broker, restore="skip", out_files=("in_out.mp4",))
    res = do_both(broker)
    assert res == {"ok": True, "ops": ["restore", "upscale"], "output": "out/upscale.mp4", "restore_skipped": True}
    assert Path(broker.STAGING, JOB, "out", "upscale.mp4").read_bytes() == b"up" and list(broker.host.iterdir()) == []


def test_both_clean_zero_restore_counts_as_skipped_but_still_delivers(broker):
    prep(broker)
    both_wrapper(broker, done="done: {r} (0 of 341 frames restored, 6 s)")
    assert do_both(broker)["restore_skipped"] is True and list(broker.host.iterdir()) == []


@pytest.mark.parametrize("kw", [
    dict(restore="none"),  # neither evidence nor the official skip
    dict(restore="skip", out_files=("restored_out.mp4",)),  # skip path must upscale the original (in_out.mp4)
    dict(restore="ok", out_files=("in_out.mp4",)),  # restored path must upscale restored.mp4 (restored_out.mp4)
    dict(say_restored=False),  # done record but no Restored: line = looks like a skip but has a done record
    dict(done="done: /other/restored.mp4 (5 of 341 frames restored, 6 s)"),  # done record for another path
    dict(done="done: {r} (9 of 3 frames restored, 6 s)"), dict(done="done: {r} (5 of 0 frames restored, 6 s)"),
    dict(out_files=("restored_out.mp4", "x.mp4")), dict(out_files=()), dict(up="upscale-XYZ"),
    dict(rdir="both-XYZ"), dict(rdir="restore-0123abcd"),
    dict(log="Restored: {r}\nOutput folder: {f}\n"),  # Restored line without any done record
    dict(log="done: {r} (5 of 341 frames restored, 6 s)\nRestored: {r}\nRestored: {r}\nOutput folder: {f}\n")])
def test_both_bad_evidence_or_output_is_rejected_and_cleaned(broker, kw):
    prep(broker)
    both_wrapper(broker, **kw)
    with pytest.raises(broker.Refused):
        do_both(broker)
    assert not Path(broker.STAGING, JOB, "out", "upscale.mp4").exists()
    unreported = {"up", "rdir", "log"} & set(kw) or kw.get("say_restored") is False  # untrusted path lines: nothing safe to delete
    assert unreported or list(broker.host.iterdir()) == []


def test_both_restored_dims_or_duration_mismatch_fails(broker, monkeypatch):
    prep(broker)
    both_wrapper(broker)
    monkeypatch.setattr(broker, "_media", lambda path: (640, 480, 10.0) if path.endswith("in.mp4") else (320, 240, 10.0))
    with pytest.raises(broker.Refused):
        do_both(broker)
    assert not Path(broker.STAGING, JOB, "out", "upscale.mp4").exists() and list(broker.host.iterdir()) == []


def test_both_symlinked_restored_file_is_rejected(broker, tmp_path):
    prep(broker)
    both_wrapper(broker)
    real = FakePopen.behave

    def go():
        out = real()
        r = broker.host / "both-0123abcd" / "restored.mp4"
        r.unlink()
        r.symlink_to(tmp_path / "elsewhere")
        (tmp_path / "elsewhere").write_bytes(b"secret")
        return out
    FakePopen.behave = staticmethod(go)
    with pytest.raises(broker.Refused):
        do_both(broker)
    assert (tmp_path / "elsewhere").read_bytes() == b"secret"  # never followed or deleted


def test_both_wrapper_failure_and_timeout_clean_both_folders(broker):
    prep(broker)
    both_wrapper(broker)
    FakePopen.rc = 1
    with pytest.raises(broker.Refused, match="wrapper exited 1"):
        do_both(broker)
    assert list(broker.host.iterdir()) == [] and not Path(broker.STAGING, JOB, "out").exists()
    both_wrapper(broker)
    FakePopen.rc, FakePopen.timeout_first = 0, True
    with pytest.raises(broker.Refused, match="timed out"):
        do_both(broker)
    assert list(broker.host.iterdir()) == [] and signal.SIGTERM in broker.sigs


def test_both_dispatch_through_handle_and_unknown_chains_still_refused(broker):
    prep(broker)
    both_wrapper(broker)
    raw = json.dumps({"cmd": "run", "version": 1, "job": JOB, "ops": ["restore", "upscale"]})
    assert broker.handle(raw, broker.uid, broker.gid)["output"] == "out/upscale.mp4"
    with pytest.raises(broker.Refused):
        broker.run(JOB, ("upscale", "restore"), broker.uid, broker.gid)
    assert len(FakePopen.calls) == 1


# ---- wrapper: video-both chain under one lock + Qwen pre-state ----
@pytest.fixture
def wrapper_env(tmp_path):
    """An isolated copy of the real wrapper: root check dropped, lock/hold/home redirected, every host command faked.
    `runuser` plays the service-user tools (ffprobe, mkdir helper, kukkiri, trtvideo + engine build) and logs the order
    they run in."""
    bin_, calls = tmp_path / "bin", tmp_path / "calls"
    for d in (bin_, tmp_path / "home", tmp_path / "vout"):
        d.mkdir(parents=True)
    src = WRAPPER.read_text()
    for needle in ("[[ $EUID -eq 0 ]]", "/run/lock/", "/etc/systemd/system/hyperqwen.service.d/90-manual-hold.conf", "home=/home/$VS_GPU_USER"):
        assert needle in src
    hold = tmp_path / "hold.conf"
    gpu_env = tmp_path / "gpu.env"
    gpu_env.write_text("VS_GPU_USER=svc\n")
    text = (src.replace("[[ $EUID -eq 0 ]]", "true").replace("/run/lock/", f"{tmp_path}/")
            .replace("/etc/systemd/system/hyperqwen.service.d/90-manual-hold.conf", str(hold))
            .replace("home=/home/$VS_GPU_USER", f"home={tmp_path}/home"))
    for name in ("video-both", "kukkiri", "video-upscale"):
        (tmp_path / name).write_text(text)
    stubs = {
        "flock": 'echo flock >> "$CALLS"',
        "nvidia-smi": 'echo 0',
        "curl": 'exit 0',
        "sleep": 'exit 0',
        "systemctl": ('echo "systemctl $*" >> "$CALLS"\n'
                      'case "$1" in is-active) echo "$FAKE_ACTIVE"; [ "$FAKE_ACTIVE" = active ];; '
                      'show) echo inactive;; esac'),
        "runuser": f'''shift 3
case "$1" in
  /usr/bin/ffprobe) echo probe >> "$CALLS"; echo "$FAKE_DIMS";;
  python3) echo "mkdir $4" >> "$CALLS"; mktemp -d "{tmp_path}/vout/$4XXXXXXXX";;
  */kukkiri)
    echo kukkiri >> "$CALLS"; out="${{!#}}"
    case "$FAKE_RESTORE" in
      ok) printf 'frame 1\\rdone: %s (5 of 341 frames restored, 6 s)\\n' "$out"; echo restored > "$out";;
      skip) printf 'frame 1\\r%s\\n' "$FAKE_SKIP"; exit 2;;
      *) echo boom; exit 3;;
    esac;;
  */export-onnx|*/prepare-onnx|*/build-engine|*/trtvideo)
    tool=${{1##*/}}; echo "$tool $*" >> "$CALLS"; first=$2; shift
    while [ $# -gt 0 ]; do case "$1" in --output-dir|--output|-o|--size) eval "a_${{1//-/}}=\\$2";; esac; shift; done
    case "$tool" in
      export-onnx) echo onnx > "$a_outputdir/model_$a_size.onnx";;
      prepare-onnx) echo fp16 > "${{first%.onnx}}_fp16.onnx";;
      build-engine) echo partial > "$a_o"; [ "$FAKE_BUILD" = ok ] || exit 4; echo engine > "$a_o";;
      trtvideo) [ "$FAKE_TRT" = ok ] || exit 5; echo up > "$a_output";;
    esac;;
  *) exec "$@";;
esac''',
    }
    for name, body in stubs.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    video = tmp_path / "in.mp4"
    video.write_bytes(b"x")

    def run(job, active="active", restore="ok", dims="1280,720", hold_file=False, args=(), build="ok", trt="ok"):
        calls.write_text("")
        hold.unlink(missing_ok=True)
        if hold_file:
            hold.write_text("")
        argv = [str(tmp_path / job)] + (["restore"] if job == "kukkiri" else []) + list(args) + [str(video)]
        r = subprocess.run(["bash", *argv], capture_output=True, text=True, timeout=60, env={
            "FAKE_BUILD": build, "FAKE_TRT": trt,
            "PATH": f"{bin_}:/usr/bin:/bin", "CALLS": str(calls), "FAKE_ACTIVE": active, "FAKE_RESTORE": restore,
            "FAKE_DIMS": dims, "FAKE_SKIP": SKIP, "VS_GPU_ENV": str(gpu_env)})
        return r, calls.read_text().splitlines()
    run.tmp = tmp_path
    return run


def test_wrapper_both_runs_restore_then_upscale_under_one_lock_stop_and_restart(wrapper_env):
    r, calls = wrapper_env("video-both")
    assert r.returncode == 0, r.stderr
    assert calls.count("flock") == 1 and calls.count("systemctl stop hyperqwen.service") == 1
    assert calls.count("systemctl start hyperqwen.service") == 1  # EXIT trap restarts once, after the whole chain
    order = [c.split()[0] if not c.startswith("mkdir") else c for c in calls]
    assert order.index("systemctl") < order.index("mkdir both-") < order.index("kukkiri") < order.index("mkdir upscale-")
    assert calls.index("systemctl start hyperqwen.service") > max(i for i, c in enumerate(calls) if c.startswith("trtvideo"))
    trt = [c for c in calls if c.startswith("trtvideo ")]
    assert len(trt) == 1 and re.search(r"--input \S+/both-\w{8}/restored\.mp4 ", trt[0])  # upscales the RESTORED file
    assert f"--engine {wrapper_env.tmp}/home/trt-engines/RealESRGAN_x2plus/1280x720/model.engine" in trt[0]
    assert "--log-interval 9000 --result-json" in trt[0] and "/upscale-" not in trt[0]  # never writes into $output
    assert order.index("export-onnx") < order.index("prepare-onnx") < order.index("build-engine") < order.index("trtvideo")
    assert calls.index("mkdir upscale-") < calls.index("mkdir .trtwork-")
    out = Path(re.search(r"^Output folder: (\S+)$", r.stdout, re.M).group(1))
    assert [p.name for p in out.iterdir()] == ["restored_out.mp4"]  # exactly one file, as the broker requires
    assert not list((wrapper_env.tmp / "vout").glob(".trtwork-*"))  # intermediates cleaned
    log = r.stdout
    assert re.search(r"^done: \S+/both-\w{8}/restored\.mp4 \(5 of 341 frames restored, 6 s\)$", log, re.M)
    assert re.search(r"^Restored: \S+/both-\w{8}/restored\.mp4$", log, re.M) and re.search(r"^Output folder: \S+/upscale-\w{8}$", log, re.M)


def test_wrapper_both_restore_skip_falls_back_to_upscaling_the_original(wrapper_env):
    r, calls = wrapper_env("video-both", restore="skip")
    assert r.returncode == 0, r.stderr
    trt = next(c for c in calls if c.startswith("trtvideo "))
    assert "/in.mp4 " in trt and "restored.mp4" not in trt and "Restored:" not in r.stdout
    out = Path(re.search(r"^Output folder: (\S+)$", r.stdout, re.M).group(1))
    assert [p.name for p in out.iterdir()] == ["in_out.mp4"]
    assert calls.count("flock") == 1 and calls.count("systemctl start hyperqwen.service") == 1


def test_wrapper_both_restore_failure_never_upscales_and_still_restarts_qwen(wrapper_env):
    r, calls = wrapper_env("video-both", restore="fail")
    assert r.returncode == 3 and not any(c.startswith("trtvideo") for c in calls)
    assert calls.count("systemctl start hyperqwen.service") == 1


@pytest.mark.parametrize("dims", ["1920,1080", "3840,2160"])
def test_wrapper_both_tall_source_exits_before_lock(wrapper_env, dims):
    r, calls = wrapper_env("video-both", dims=dims)
    assert r.returncode == 2 and "already 1080p or taller" in r.stderr and calls == ["probe"]


def engine(tmp, model, dims):
    return tmp / "home" / "trt-engines" / model / dims / "model.engine"


def test_wrapper_upscale_chains_4x_then_2x_and_reuses_cached_engines(wrapper_env):
    r, calls = wrapper_env("video-upscale", dims="320,240", args=["--1080p"])
    assert r.returncode == 0, r.stderr
    trt = [c for c in calls if c.startswith("trtvideo ")]
    e4, e2 = engine(wrapper_env.tmp, "RealESRGAN_x4plus", "320x240"), engine(wrapper_env.tmp, "RealESRGAN_x2plus", "1280x960")
    assert len(trt) == 2 and f"--engine {e4} " in trt[0] and f"--engine {e2} " in trt[1]
    assert re.search(r"--input \S+/in\.mp4 --output (\S+/\.trtwork-\w{8}/pass1\.mp4) ", trt[0])
    assert "/.trtwork-" in trt[1].split("--input ")[1].split()[0]  # pass 2 consumes pass 1's intermediate
    builds = [c for c in calls if c.startswith("export-onnx ")]
    assert len(builds) == 2 and "RealESRGAN_x4plus.pth" in builds[0] and "--size 320x240" in builds[0]
    assert "RealESRGAN_x2plus.pth" in builds[1] and "--size 1280x960" in builds[1] and "--name model" in builds[1]
    assert e4.read_text() == "engine\n" and e2.read_text() == "engine\n"
    out = Path(re.search(r"^Output folder: (\S+)$", r.stdout, re.M).group(1))
    assert [p.name for p in out.iterdir()] == ["in_out.mp4"] and not list((wrapper_env.tmp / "vout").glob(".trtwork-*"))
    r, calls = wrapper_env("video-upscale", dims="320,240", args=["--1080p"])  # cache hit: no rebuild
    assert r.returncode == 0 and not any(c.startswith(("export-onnx", "build-engine")) for c in calls)
    assert sum(c.startswith("trtvideo ") for c in calls) == 2


@pytest.mark.parametrize("dims,model,size", [("1280,720", "RealESRGAN_x2plus", "1280x720"),
                                             ("640,480", "RealESRGAN_x4plus", "640x480")])
def test_wrapper_upscale_1080p_single_pass(wrapper_env, dims, model, size):
    r, calls = wrapper_env("video-upscale", dims=dims, args=["--1080p"])
    trt = [c for c in calls if c.startswith("trtvideo ")]
    assert r.returncode == 0 and len(trt) == 1 and f"--engine {engine(wrapper_env.tmp, model, size)} " in trt[0]


def test_wrapper_legacy_upscale_is_one_2x_pass_even_for_tall_input(wrapper_env):
    r, calls = wrapper_env("video-upscale", dims="1920,1080")
    trt = [c for c in calls if c.startswith("trtvideo ")]
    assert r.returncode == 0, r.stderr
    assert len(trt) == 1 and f"--engine {engine(wrapper_env.tmp, 'RealESRGAN_x2plus', '1920x1080')} " in trt[0]


def test_wrapper_failed_engine_build_is_not_cached_and_cleans_up(wrapper_env):
    r, calls = wrapper_env("video-upscale", dims="1280,720", args=["--1080p"], build="fail")
    assert r.returncode == 4 and "Output folder:" not in r.stdout and not any(c.startswith("trtvideo") for c in calls)
    assert not engine(wrapper_env.tmp, "RealESRGAN_x2plus", "1280x720").exists()  # partial engine removed
    assert not list((wrapper_env.tmp / "vout").glob(".trtwork-*"))
    assert calls.count("systemctl start hyperqwen.service") == 1


def test_wrapper_trtvideo_failure_leaves_empty_output_and_cleans_up(wrapper_env):
    r, calls = wrapper_env("video-upscale", dims="1280,720", args=["--1080p"], trt="fail")
    assert r.returncode == 5 and "Output folder:" not in r.stdout
    assert [list(d.iterdir()) for d in (wrapper_env.tmp / "vout").glob("upscale-*")] == [[]]
    assert not list((wrapper_env.tmp / "vout").glob(".trtwork-*"))
    assert calls.count("systemctl start hyperqwen.service") == 1


@pytest.mark.parametrize("job", ["kukkiri", "video-both"])
@pytest.mark.parametrize("active,restarts", [("active", 1), ("inactive", 0), ("failed", 0), ("activating", 1)])
def test_wrapper_restarts_qwen_only_if_it_was_active_before_the_job(wrapper_env, job, active, restarts):
    r, calls = wrapper_env(job, active=active)
    assert r.returncode == 0, r.stderr
    assert calls.count("systemctl stop hyperqwen.service") == 1  # still stopped (idempotent) so the GPU is free
    assert calls.count("systemctl start hyperqwen.service") == restarts
    assert ("leaving it stopped" in r.stderr) == (restarts == 0)


def test_wrapper_manual_hold_still_blocks_restart_even_if_active_before(wrapper_env):
    r, calls = wrapper_env("kukkiri", active="active", hold_file=True)
    assert r.returncode == 0 and calls.count("systemctl start hyperqwen.service") == 0 and "manually held" in r.stderr


# ---- pause/resume/cancel: control command, pause-aware _wait, cancelled run, client ----
import time


def until(cond, secs=5):
    end = time.time() + secs
    while not cond():
        assert time.time() < end, "timed out waiting"
        time.sleep(0.005)


class BlockPopen:
    """A wrapper that 'runs' until `ev` is set; communicate() honours its timeout like the real one."""
    pid = 4242

    def __init__(self, log="out\n"):
        self.ev, self.log, self.returncode = threading.Event(), log, None

    def communicate(self, timeout=None):
        if not self.ev.wait(timeout):
            raise subprocess.TimeoutExpired("w", timeout)
        self.returncode = 0
        return self.log, None


@pytest.fixture
def ctl(broker, monkeypatch, tmp_path):
    """Broker with the run dir in tmp, a fast poll, and killpg recording signals (TERM/KILL end the fake wrapper)."""
    monkeypatch.setattr(broker, "ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.setattr(broker, "CTL", str(tmp_path / "active.ctl"))
    monkeypatch.setattr(broker, "POLL", 0.01)
    broker.p = BlockPopen()
    broker.sigs = []

    def kill(pid, sig):
        broker.sigs.append(sig)
        if sig in (signal.SIGTERM, signal.SIGKILL):
            broker.p.ev.set()
    monkeypatch.setattr(os, "killpg", kill)
    broker.send = lambda a: (until(lambda: os.path.exists(broker.ACTIVE)), broker._atomic(broker.CTL, a))
    return broker


@pytest.mark.parametrize("raw", [
    {"cmd": "control", "action": "stop"}, {"cmd": "control", "action": ["cancel"]}, {"cmd": "control"},
    {"cmd": "control", "action": "cancel", "job": JOB}, {"cmd": "control", "action": "cancel", "x": 1}])
def test_control_parsing_is_strict(ctl, raw):
    with pytest.raises(ctl.Refused):
        ctl.handle(json.dumps(raw), ctl.uid, ctl.gid)
    assert not os.path.exists(ctl.CTL)


def test_control_no_active_job_is_a_reply_not_an_error(ctl):
    req = json.dumps({"cmd": "control", "action": "pause"})
    no = {"ok": False, "error": "no active job", "no_active": True}
    assert ctl.handle(req, ctl.uid, ctl.gid) == no  # no ACTIVE file
    pid = os.fork()  # (subprocess.Popen is faked here) a reaped child = a dead pid
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    Path(ctl.ACTIVE).write_text(json.dumps({"pgid": pid, "started": 1.0}))
    assert ctl.handle(req, ctl.uid, ctl.gid) == no  # stale: its group is gone
    Path(ctl.ACTIVE).write_text("garbage")
    assert ctl.handle(req, ctl.uid, ctl.gid) == no
    assert not os.path.exists(ctl.CTL)


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_control_writes_the_action_for_the_running_process(ctl, action):
    Path(ctl.ACTIVE).write_text(json.dumps({"pgid": os.getpid(), "started": 1.0}))  # a live group
    assert ctl.handle(json.dumps({"cmd": "control", "action": action}), ctl.uid, ctl.gid) == {"ok": True}
    assert Path(ctl.CTL).read_text() == action


def test_wait_normal_exit_and_timeout_semantics_unchanged(ctl, monkeypatch):
    ctl.p.ev.set()
    assert ctl._wait(ctl.p) == ("out\n", False, False) and ctl.sigs == []
    assert not os.path.exists(ctl.ACTIVE) and not os.path.exists(ctl.CTL)  # run record removed
    ctl.p = BlockPopen()
    monkeypatch.setattr(ctl, "RUN_TIMEOUT", 0.05)
    assert ctl._wait(ctl.p) == ("out\n", True, False) and ctl.sigs == [signal.SIGTERM]
    ctl.p, ctl.sigs = BlockPopen(), []  # a wrapper that ignores TERM is KILLed only after GRACE
    monkeypatch.setattr(ctl, "GRACE", 0.05)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: (ctl.sigs.append(sig), sig == signal.SIGKILL and ctl.p.ev.set()))
    assert ctl._wait(ctl.p) == ("out\n", True, False) and ctl.sigs == [signal.SIGTERM, signal.SIGKILL]


def test_wait_pause_resume_cancel_signal_the_group(ctl):
    seen = {}

    def go():
        until(lambda: os.path.exists(ctl.ACTIVE))
        seen["active"] = json.loads(Path(ctl.ACTIVE).read_text())
        for act, want in (("pause", signal.SIGSTOP), ("resume", signal.SIGCONT)):
            ctl._atomic(ctl.CTL, act)
            until(lambda: want in ctl.sigs)
        ctl.send("pause")
        until(lambda: ctl.sigs.count(signal.SIGSTOP) == 2)
        ctl.send("cancel")  # cancelling a paused job: CONT first, or the TERM would stay pending
    t = threading.Thread(target=go)
    t.start()
    assert ctl._wait(ctl.p) == ("out\n", False, True)
    t.join()
    assert ctl.sigs == [signal.SIGSTOP, signal.SIGCONT, signal.SIGSTOP, signal.SIGCONT, signal.SIGTERM]
    assert seen["active"]["pgid"] == 4242 and isinstance(seen["active"]["started"], float)
    assert not os.path.exists(ctl.ACTIVE) and not os.path.exists(ctl.CTL)


def test_wait_paused_time_does_not_count_against_the_timeout(ctl, monkeypatch):
    monkeypatch.setattr(ctl, "RUN_TIMEOUT", 0.5)

    def go():
        ctl.send("pause")
        until(lambda: signal.SIGSTOP in ctl.sigs)
        time.sleep(0.8)  # longer than the whole timeout
        ctl.send("resume")
        until(lambda: signal.SIGCONT in ctl.sigs)
        ctl.p.ev.set()
    t = threading.Thread(target=go)
    t.start()
    assert ctl._wait(ctl.p) == ("out\n", False, False)
    t.join()
    assert ctl.sigs == [signal.SIGSTOP, signal.SIGCONT]


def test_wait_service_stop_is_forwarded_not_fatal_and_handler_restored(ctl):
    before = signal.getsignal(signal.SIGTERM)

    def go():
        until(lambda: os.path.exists(ctl.ACTIVE))
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # what systemd's stop does to the broker
    t = threading.Thread(target=go)
    t.start()
    assert ctl._wait(ctl.p) == ("out\n", False, True) and ctl.sigs == [signal.SIGTERM]  # wrapper TERMed, broker alive
    t.join()
    assert signal.getsignal(signal.SIGTERM) == before


def test_wait_ignores_a_stale_command_from_an_earlier_run(ctl):
    ctl._atomic(ctl.CTL, "cancel")
    ctl.p.ev.set()
    assert ctl._wait(ctl.p) == ("out\n", False, False) and ctl.sigs == []


def test_run_cancelled_returns_cancelled_without_validating_and_cleans(broker, monkeypatch):
    prep(broker)
    out = []

    def fake_wait(p):  # the wrapper got TERM mid-run: it printed its folder and exited 143
        out.append(FakePopen.behave())
        return out[0], False, True
    monkeypatch.setattr(broker, "_wait", fake_wait)
    res = broker.run(JOB, ("upscale",), broker.uid, broker.gid)
    assert res == {"ok": False, "cancelled": True, "error": "cancelled by operator"}
    assert not Path(broker.STAGING, JOB, "out").exists()  # nothing validated or copied
    assert list(broker.host.iterdir()) == []  # the generated folder is still removed
    assert [n for n in os.listdir(broker.STAGING) if n.startswith(".in-")] == []


def test_restore_and_both_cancelled_clean_up_and_report_cancelled(broker, monkeypatch):
    prep(broker)
    monkeypatch.setattr(broker, "_wait", lambda p: ("", False, True))
    assert broker.run(JOB, ("restore",), broker.uid, broker.gid)["cancelled"] is True
    assert [n for n in os.listdir(broker.STAGING) if n.startswith((".restore-", ".in-"))] == []
    both_wrapper(broker)
    monkeypatch.setattr(broker, "_wait", lambda p: (FakePopen.behave(), False, True))
    assert broker.run(JOB, ("restore", "upscale"), broker.uid, broker.gid) == {
        "ok": False, "cancelled": True, "error": "cancelled by operator"}
    assert list(broker.host.iterdir()) == [] and not Path(broker.STAGING, JOB, "out").exists()


def test_client_cancelled_reply_raises_cancelled_outcome_and_still_cleans_up(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f = FakeBroker(cfg, run_result={"ok": False, "cancelled": True, "error": "cancelled by operator"})
    with pytest.raises(MediaError, match="cancelled by operator") as e:
        HppcUpscaler(cfg, f).upscale(src, tmp_path / "o.mp4", 10)
    assert e.value.outcome == "cancelled" and not (tmp_path / "o.mp4").exists()
    assert f.cmds() == ["prepare", "run", "cleanup"] and not any(Path(cfg.staging).iterdir())


def test_client_run_call_blocks_without_timeout_but_prepare_and_cleanup_keep_theirs(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = mkcfg(tmp_path)
    f, seen = FakeBroker(cfg), []

    def connect(path, timeout):
        s = f(path, timeout)
        s.settimeout(timeout)  # what the real connect does
        seen.append(s)
        return s
    HppcUpscaler(cfg, connect).upscale(src, tmp_path / "o.mp4", 10)
    f.cmds()
    assert [x.gettimeout() for x in seen] == [60, None, 60]


def test_send_control_one_line_each_way(tmp_path):
    from videosvc.hppc import send_control
    got = []

    def connect(path, timeout):
        a, b = socket.socketpair()

        def serve():
            with b:
                got.append(json.loads(b.makefile().readline()))
                b.sendall(b'{"ok": true}\n')
        threading.Thread(target=serve).start()
        return a
    assert send_control(SOCK, "pause", connect=connect) == {"ok": True}
    assert got == [{"cmd": "control", "action": "pause"}]
    assert send_control(tmp_path / "nope.sock", "cancel") is None  # broker unreachable
