import subprocess
from pathlib import Path

D = Path(__file__).parent.parent / "deploy/hppc/native"
SH = D / "setup-native.sh"


def sh(*a):
    return subprocess.run(["sh", str(SH), *a], capture_output=True, text=True)


def test_script_modes():
    assert subprocess.run(["sh", "-n", str(SH)]).returncode == 0
    assert sh().returncode == 2 and sh("bogus").returncode == 2
    assert sh("plan").returncode in (0, 1)  # needs a real uv + uv.lock; full plan output checked below


def test_apply_and_rollback_refuse_non_root():
    import os
    if os.geteuid() != 0:
        assert sh("apply").returncode == 1 and sh("rollback").returncode == 1


def test_app_unit_runs_as_10001_account_on_loopback_env():
    u = (D / "video-service.service").read_text()
    assert "User=video-service-sock" in u and "Group=video-service-sock" in u
    assert "ReadWritePaths=/var/lib/video-service/work /var/lib/video-service/staging /mnt/nas" in u and "NoNewPrivileges=yes" in u
    assert "RequiresMountsFor=/mnt/nas" in u
    assert u.split("[Install]")[1].strip() == "WantedBy=multi-user.target"
    assert "After=network.target docker.service hppc-video-broker.socket" in u and "Wants=docker.service" in u
    assert "proxy" not in u and not list(D.glob("*proxy*"))  # socat sidecar is gone
    e = (D / "native.env.example").read_text()
    assert "VS_HOST=127.0.0.1" in e and "VS_PORT=8080" in e and "@127.0.0.1:5432/" in e and "0.0.0.0" not in e


def test_setup_has_no_proxy_or_docker_changes():
    s = SH.read_text()
    assert "proxy" not in s.lower() and "15432" not in s and "docker rm" not in s and "docker run" not in s


def test_setup_prepares_env_dir_safely():
    s = SH.read_text()
    assert 'chgrp $ACCT "$ENVDIR"; chmod 0750 "$ENVDIR"' in s
    assert s.index("chgrp $ACCT") > s.index("# --- changes ---")  # only after every guard
    assert "root 700" in s and "-perm 600" in s and "chmod -R" not in s and "docker rm" not in s
    pg_check = next(l for l in s.splitlines() if l.lstrip().startswith('[ -z "$(find "$PG"'))
    assert "-user" not in pg_check  # container-owned (999:999) secrets inside the root 0700 dir are allowed


# ---- behavioral tests of setup-native.sh with stubbed tools (no root, no docker, no systemd) ----
import stat as _stat  # noqa: E402

PW = "a" * 64
GOOD_ENV = (
    f"VS_DATABASE_URL=postgresql://video_service:{PW}@127.0.0.1:5432/video_service\n"
    'VS_ROOTS={"media":"@NAS@"}\nVS_PUBLISH_ROOTS={"media":"@NAS@"}\nVS_PUBLISH_REQUIRED=true\n'
    "VS_WORK_DIR=@WORK@\nVS_HOST=127.0.0.1\nVS_PORT=8080\nVS_PROCESSING=real\n"
    'VS_HPPC={"socket":"@SOCK@","staging":"@STAGING@"}\n'
)
PG_LISTEN = "LISTEN 0 244 127.0.0.1:5432 0.0.0.0:*"
PY = __import__("sys").executable

STUBS = {
    "id": "echo 0",
    "getent": "echo video-service-sock:x:10001:10001::/:/usr/sbin/nologin",
    "setpriv": 'while [ "$1" != --clear-groups ]; do shift; done; shift; exec "$@"',
    "ffmpeg": "exit 0",
    "ss": 'case "$*" in *5432*) echo "$LISTEN_PG";; *) echo "$LISTEN";; esac',
    "chgrp": 'echo "chgrp $*" >> @LOG@; echo "$2" >> @GROUPS@',
    "chmod": 'echo "chmod $*" >> @LOG@; exec /bin/chmod "$@"',
    "systemctl": 'echo "systemctl $*" >> @LOG@; [ "$1" = show ] && echo "$LOADSTATE"; exit 0',
    # strip -o/-g (non-root cannot chown) and log the call
    "install": 'echo "install $*" >> @LOG@; a=; while [ $# -gt 0 ]; do case $1 in -o|-g) shift 2;; *) a="$a $1"; shift;; esac; done; exec /usr/bin/install $a',
    "python3": f'exec {PY} "$@"',
    # uv stub: log; `venv` makes the dir; `sync` records the env it was given
    "uv": 'echo "uv $*" >> @LOG@\ncase $1 in venv) shift; for a; do :; done; mkdir -p "$a";; sync) echo "env $UV_PROJECT_ENVIRONMENT" >> @LOG@;; esac\nexit 0',
    "docker": 'echo "docker $*" >> @LOG@\ncase "$*" in\n *Running*) echo true;;\n *NetworkMode*) echo "$NETMODE";;\nesac\nexit 0',
}
PYSTUBS = {  # run with the test interpreter
    "stat": 'import os,sys\nfmt=sys.argv[sys.argv.index("-c")+1]; p=sys.argv[-1]; m=os.stat(p).st_mode & 0o7777\n'
            'g="video-service-sock" if p in open(os.environ["GROUPS_FILE"]).read().split() else "root"\n'
            'for k,v in (("%a",oct(m)[2:]),("%u","10001" if p.endswith(".sock") else "0"),("%U","root"),("%G",g)): fmt=fmt.replace(k,v)\nprint(fmt)',
    "find": 'import os,sys\nme=__import__("pwd").getpwuid(os.getuid()).pw_name\n'
            'os.execv("/usr/bin/find",["find"]+[me if a=="root" else a for a in sys.argv[1:]])',
}


class Host:
    """Fake host: stat reports root owner (group from chgrp log); other tools log their calls."""

    def __init__(self, t):
        self.t = t
        self.log, self.groups = t / "log", t / "groups"
        self.log.write_text("")
        b = t / "bin"
        b.mkdir()
        for n in ("units", "etc", "work", "nas", "staging"):
            (t / n).mkdir()
        self.etc, self.sock = t / "etc", t / "broker.sock"
        self.etc.chmod(0o700)
        (t / "staging").chmod(0o755)
        self._srv = __import__("socket").socket(__import__("socket").AF_UNIX)  # script needs a real socket (-S)
        self._srv.bind(str(self.sock))
        self.sock.chmod(0o600)
        env = self.etc / "native.env"
        env.write_text(GOOD_ENV.replace("@NAS@", str(t / "nas")).replace("@WORK@", str(t / "work"))
                       .replace("@SOCK@", str(self.sock)).replace("@STAGING@", str(t / "staging")))
        env.chmod(0o640)
        self.groups.write_text(f"{env}\n")
        for n, body in STUBS.items():
            (b / n).write_text("#!/bin/sh\n" + body.replace("@LOG@", str(self.log)).replace("@GROUPS@", str(self.groups)) + "\n")
        for n, body in PYSTUBS.items():
            (b / n).write_text(f"#!{PY} -I\n{body}\n")
        for f in b.iterdir():
            f.chmod(0o755)
        self.bin = b
        self.src = t / "src"  # fake project: lock presence/currency is what the script checks
        (self.src / "videosvc/migrations").mkdir(parents=True)
        for f in ("pyproject.toml", "uv.lock", "videosvc/migrations/001.sql"):
            (self.src / f).write_text("x")

    def run(self, mode, **kw):
        t = self.t
        e = {"PATH": f"{self.bin}:/usr/bin:/bin", "UNITS": t / "units", "VENV": t / "opt/venv", "APPDIR": t / "opt/app", "UV": self.bin / "uv", "SRC": self.src, "PYTHON": self.bin / "python3", "ENVDIR": self.etc,
             "WORK": t / "work", "NAS_MOUNT": t / "nas", "SOCK": self.sock, "STAGING": t / "staging",
             "GROUPS_FILE": self.groups,
             "LOADSTATE": "not-found", "LISTEN": "", "LISTEN_PG": PG_LISTEN, "NETMODE": "host"}
        e.update(kw)
        return subprocess.run(["sh", str(SH), mode], capture_output=True, text=True, env={k: str(v) for k, v in e.items()})

    def lines(self):
        return self.log.read_text().splitlines()


def _mode(p):
    return _stat.S_IMODE(p.stat().st_mode)


def test_plan_validates_and_changes_nothing(tmp_path):
    h = Host(tmp_path)
    r = h.run("plan")
    assert r.returncode == 0 and "nothing changed" in r.stdout and "uv sync --locked --no-dev" in r.stdout
    assert h.lines() == ["uv lock --check --project " + str(h.src)]
    (h.src / "uv.lock").unlink()
    assert "uv.lock missing" in h.run("plan").stderr


def test_apply_installs_exactly(tmp_path):
    h = Host(tmp_path)
    (h.etc / "postgres").mkdir(mode=0o700)
    for f, m in (("postgres/app-password", 0o600), ("app.env", 0o600), ("app.env.example", 0o644)):
        (h.etc / f).write_text("x")
        (h.etc / f).chmod(m)
    r = h.run("apply")
    assert r.returncode == 0, r.stderr
    L = h.lines()
    assert L.index(f"chgrp video-service-sock {h.etc}") < L.index(f"chmod 0750 {h.etc}")  # chgrp before widening
    assert not any(l.startswith(("systemctl enable", "systemctl start", "docker rm", "docker stop", "docker run")) for l in L)
    assert "systemctl daemon-reload" in L
    assert (_mode(h.etc), _mode(h.etc / "postgres"), _mode(h.etc / "postgres/app-password"), _mode(h.etc / "app.env")) == (0o750, 0o700, 0o600, 0o600)
    u = tmp_path / "units"
    assert [p.name for p in u.iterdir()] == ["video-service.service"]
    unit = (u / "video-service.service").read_text()
    assert unit == (D / "video-service.service").read_text().replace("@UV@", str(h.bin / "uv"))
    assert f"ExecStart={h.bin}/uv run --locked --no-sync --project /opt/video-service/app python -m videosvc" in unit
    assert "UV_PROJECT_ENVIRONMENT=/opt/video-service/venv" in unit
    assert (tmp_path / "opt/venv/.video-service-native").exists() and (tmp_path / "opt/app/.video-service-native").exists()
    assert (tmp_path / "opt/app/uv.lock").exists() and (tmp_path / "opt/app/pyproject.toml").exists() and (tmp_path / "opt/app/videosvc/migrations").is_dir()
    assert f"uv sync --locked --no-dev --no-editable --python {h.bin}/python3 --project {tmp_path}/opt/app" in L
    assert f"env {tmp_path}/opt/venv" in L and "uv lock --check" in " ".join(L)
    assert not any(l.startswith("docker") and not l.startswith("docker inspect") for l in L)  # DB container only inspected


def _refused(h, **kw):
    r = h.run("apply", **kw)
    assert r.returncode == 1 and "FAIL" in r.stderr, r.stderr
    assert not any(l.startswith(("chgrp", "chmod", "uv venv", "uv sync", "install")) for l in h.lines())  # nothing changed
    assert not list((h.t / "units").iterdir()) and not (h.t / "opt").exists()
    return r.stderr


def test_apply_refuses_collisions_before_any_change(tmp_path):
    h = Host(tmp_path)
    assert "systemd already knows" in _refused(h, LOADSTATE="loaded")
    assert "8080 already listening" in _refused(h, LISTEN="LISTEN 0 1 127.0.0.1:8080")
    for name in ("video-service.service", "video-service.service.d"):
        p = tmp_path / "units" / name
        p.mkdir() if name.endswith(".d") else p.write_text("old")
        assert "already exists" in _refused_keep(h, p)
        p.rmdir() if name.endswith(".d") else p.unlink()
    d = tmp_path / "units/video-service.service"
    d.symlink_to("/nonexistent")  # dangling symlink still counts
    assert "already exists" in _refused_keep(h, d)
    d.unlink()
    assert h.run("apply").returncode == 0


def test_apply_requires_loopback_host_networked_postgres(tmp_path):
    h = Host(tmp_path)
    assert "not host-networked" in _refused(h, NETMODE="bridge")
    assert "127.0.0.1 only" in _refused(h, LISTEN_PG="")  # nothing listening
    assert "127.0.0.1 only" in _refused(h, LISTEN_PG=PG_LISTEN + "\nLISTEN 0 244 0.0.0.0:5432 0.0.0.0:*")
    assert "127.0.0.1 only" in _refused(h, LISTEN_PG="LISTEN 0 244 [::1]:5432 [::]:*")
    assert "127.0.0.1 only" in _refused(h, LISTEN_PG="LISTEN 0 244 *:5432 *:*")


def _refused_keep(h, existing):
    r = h.run("apply")
    assert r.returncode == 1 and "FAIL" in r.stderr
    assert not any(l.startswith(("chgrp", "chmod", "uv venv", "uv sync", "install")) for l in h.lines())
    assert not (h.t / "opt").exists() and {p.name for p in (h.t / "units").iterdir()} == {existing.name}
    return r.stderr


def test_apply_refuses_exposed_env_dir(tmp_path):
    h = Host(tmp_path)
    app = h.etc / "app.env"
    app.write_text("x")
    app.chmod(0o640)  # would become group-readable once the dir is 0750
    assert "not root-owned/private" in _refused(h)
    app.chmod(0o600)
    tpl = h.etc / "app.env.example"  # public root-owned regular template is allowed; a symlink or writable one is not
    tpl.write_text("x")
    tpl.chmod(0o666)
    assert "not root-owned/private" in _refused(h)
    tpl.unlink()
    tpl.symlink_to(app)
    assert "not root-owned/private" in _refused(h)
    tpl.unlink()
    pg = h.etc / "postgres"
    pg.mkdir(mode=0o750)
    assert "must stay root 0700" in _refused(h)
    pg.chmod(0o700)
    (pg / "pw").write_text("x")
    (pg / "pw").chmod(0o644)
    assert "contents" in _refused(h)
    (pg / "pw").chmod(0o600)
    h.etc.chmod(0o755)
    assert "0700 or" in _refused(h)
    h.etc.chmod(0o700)
    (h.etc / "native.env").chmod(0o644)
    assert "0640" in _refused(h)


def test_rollback_removes_only_owned(tmp_path):
    h = Host(tmp_path)
    assert h.run("apply").returncode == 0
    h.log.write_text("")
    r = h.run("rollback")
    assert r.returncode == 0, r.stderr
    assert not list((tmp_path / "units").iterdir()) and not (tmp_path / "opt/venv").exists() and not (tmp_path / "opt/app").exists()
    assert not any(l.startswith("docker") for l in h.lines())  # database container never touched
    assert (h.etc / "native.env").exists() and (tmp_path / "work").exists()  # kept


def test_rollback_skips_unowned_things(tmp_path):
    h = Host(tmp_path)
    u = tmp_path / "units"
    (u / "video-service.service").write_text("[Service]\nExecStart=/bin/true\n")  # foreign unit, same name
    (tmp_path / "opt/venv").mkdir(parents=True)
    (tmp_path / "opt/venv/keep").write_text("x")  # no marker
    (tmp_path / "opt/app").mkdir()  # unowned app dir
    r = h.run("rollback")
    assert r.returncode == 1 and r.stderr.count("SKIP:") == 3
    assert (tmp_path / "opt/app").exists()
    assert (u / "video-service.service").exists() and (tmp_path / "opt/venv/keep").exists()
    assert not any(l.startswith(("docker", "systemctl disable")) for l in h.lines())


def test_apply_requires_uv_and_lock(tmp_path):
    h = Host(tmp_path)
    assert "uv not installed" in _refused(h, UV=tmp_path / "nouv")
    (h.bin / "uv").write_text('#!/bin/sh\n[ "$2" = --check ] && exit 1; exit 0\n')  # stale lock
    assert "not current" in _refused(h)
