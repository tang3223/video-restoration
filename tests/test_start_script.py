import os
import socket
import subprocess
from pathlib import Path

import pytest

SH = Path(__file__).parent.parent / "deploy/hppc/start-video-service.sh"
SECRET = "0123456789abcdef" * 4
STUB = """#!/bin/sh
echo "$@" >> "$STUB_LOG"
case "$1 $2" in
  "container inspect") [ -n "${EXISTS:-}" ]; exit $? ;;
  "network inspect") echo "${NET_INTERNAL:-true}" ;;
  "image inspect") ;;
  "run --rm") [ -z "${PROBE_FAIL:-}" ]; exit $? ;;
esac
case "$1" in
  inspect) case "$3" in *Running*) echo true ;; *Networks*) echo '{"video-service-db":{}}' ;; *Ports*) echo "${PUBLISHED:-}" ;; esac ;;
esac
"""


@pytest.fixture
def env(tmp_path):
    d = {k: tmp_path / k for k in ("nas", "work", "staging", "run", "bin")}
    for k, p in d.items():
        p.mkdir()
    d["staging"].chmod(0o755)
    (d["bin"] / "docker").write_text(STUB)
    (d["bin"] / "docker").chmod(0o755)
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(d["run"] / "broker.sock"))
    (d["run"] / "broker.sock").chmod(0o600)
    f = tmp_path / "app.env"
    f.write_text("\n".join([
        f"VS_DATABASE_URL=postgresql://video_service:{SECRET}@video-service-postgres:5432/video_service",
        'VS_ROOTS={"media":"/nas"}', 'VS_PUBLISH_ROOTS={"media":"/nas"}', "VS_WORK_DIR=/work", "VS_PROCESSING=real", "VS_PUBLISH_REQUIRED=true",
        f'VS_HPPC={{"socket":"{d["run"]}/broker.sock","staging":"{d["staging"]}"}}', ""]))
    f.chmod(0o600)
    e = {**os.environ, "PATH": f"{d['bin']}:{os.environ['PATH']}", "STUB_LOG": str(tmp_path / "log"), "ENV_FILE": str(f),
         "NAS_MOUNT": str(d["nas"]), "WORK_DIR": str(d["work"]), "STAGING": str(d["staging"]), "SOCKET_DIR": str(d["run"]),
         "APP_UID": str(os.geteuid()), "ROOT_UID": str(os.geteuid())}
    yield e, f, d, tmp_path
    s.close()


def run(e, *a):
    r = subprocess.run(["sh", str(SH), *a], env=e, capture_output=True, text=True)
    assert SECRET not in r.stdout + r.stderr
    return r


def test_syntax_and_usage(env):
    assert subprocess.run(["sh", "-n", str(SH)]).returncode == 0
    assert run(env[0]).returncode == 2 and run(env[0], "start", "--x").returncode == 2


def test_check_passes_and_single_rw_mount_dry_run(env):
    e, f, d, t = env
    assert run(e, "check").returncode == 0
    r = run(e, "start", "--dry-run")
    out = r.stdout
    assert r.returncode == 0
    for flag in ("--read-only", "--cap-drop ALL", "no-new-privileges", "-p 127.0.0.1:8080:8080", f"-v {d['nas']}:/nas ",
                 "--network video-service-db", "--user", "video-service:local-candidate"):
        assert flag in out
    assert out.count(f"{d['nas']}:") == 1 and f"{d['nas']}:/nas:ro" not in out  # one mount, rw by approval
    assert "nas-ro" not in out and "nas-publish" not in out and "--privileged" not in out and "docker.sock" not in out
    assert not any(l.startswith("run -d") for l in (t / "log").read_text().splitlines())  # dry run executes nothing


def test_default_nas_path_is_exactly_mnt_nas(env):
    e, _, _, _ = env
    e.pop("NAS_MOUNT")
    r = run(e, "check")
    assert r.returncode == (0 if os.path.isdir("/mnt/nas") else 1) and "/mnt/nas" in (r.stdout + r.stderr)


def test_refuses_existing_container_and_never_runs(env):
    e, _, _, t = env
    r = run({**e, "EXISTS": "1"}, "start")
    assert r.returncode == 1 and "already exists" in r.stderr
    assert not any(l.startswith("run -d") or l.split()[0] in ("rm", "stop") for l in (t / "log").read_text().splitlines())


@pytest.mark.parametrize("change", [
    lambda e, f, d: f.write_text(f.read_text().replace("PUBLISH_REQUIRED=true", "PUBLISH_REQUIRED=false")),
    lambda e, f, d: f.write_text(f.read_text().replace("@video-service-postgres", "@127.0.0.1")),
    lambda e, f, d: f.write_text(f.read_text().replace(SECRET, "***")),
    lambda e, f, d: f.write_text(f.read_text().replace(SECRET, SECRET[:63])),
    lambda e, f, d: f.write_text(f.read_text().replace(SECRET, SECRET + "a")),
    lambda e, f, d: f.write_text(f.read_text().replace(SECRET, SECRET[:63] + "g")),
    lambda e, f, d: f.write_text(f.read_text().replace(SECRET, SECRET[:63] + "A")),
    lambda e, f, d: f.write_text(f.read_text().replace("/video_service\n", "/other\n", 1)),
    lambda e, f, d: f.chmod(0o644),
    lambda e, f, d: d["staging"].chmod(0o775),
    lambda e, f, d: (d["run"] / "broker.sock").chmod(0o666),
    lambda e, f, d: e.update(NET_INTERNAL="false"),
    lambda e, f, d: e.update(PUBLISHED="x"),
    lambda e, f, d: e.update(PROBE_FAIL="1"),
    lambda e, f, d: e.update(NAS_MOUNT=str(d["nas"] / "missing")),
    lambda e, f, d: f.write_text(f.read_text().replace('VS_ROOTS={"media":"/nas"}', 'VS_ROOTS={"media":"/nas-ro"}')),
    lambda e, f, d: f.write_text(f.read_text().replace('VS_PUBLISH_ROOTS={"media":"/nas"}\n', "")),
    lambda e, f, d: f.write_text(f.read_text().replace('VS_PUBLISH_ROOTS={"media":"/nas"}', 'VS_PUBLISH_ROOTS={"media":"/nas-publish"}')),
])
def test_validation_failures(env, change):
    e, f, d, _ = env
    change(e, f, d)
    assert run(e, "check").returncode == 1


def test_db_probe_does_not_receive_secret_on_argv(env):
    e, _, _, t = env
    run(e, "check")
    assert SECRET not in (t / "log").read_text()
