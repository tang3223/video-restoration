#!/usr/bin/python3
"""HPPC host broker for video-service. Install root-owned as /usr/local/libexec/hppc-video-broker (see install.sh).

Runs only as `BROKER serve` from the systemd socket unit; there is no sudo/command-line interface.
(Accept=yes, stdin = the connected unix socket): one JSON request line {cmd: prepare|cleanup|run, job, [version, ops]} or {cmd: control, action: pause|resume|cancel},
one JSON reply line. In `serve` mode the caller is the socket's SO_PEERCRED uid, which must equal VS_BROKER_CLIENT_UID
(set by the root-owned unit; root is refused); staging dirs/outputs are owned by that uid. Everything below is unchanged. Accepts no paths, options or shell: JOB is 32 hex
chars, every file lives at a fixed name under STAGING/JOB, and `run` reads a strict JSON manifest from stdin.
`run` calls the existing shared GPU wrapper (via its video-upscale link) exactly ONCE; the wrapper owns the flock,
Qwen stop and recovery, so this broker never nests or bypasses it. Prints one JSON result line on stdout.

The wrapper takes exactly ONE input, prints `Output folder: <dir>` and leaves one `<stem>_out.mp4` there; run() validates
that folder/file, copies the file to STAGING/JOB/out/upscale.mp4 and always deletes the generated folder afterwards.

Restore-only is offered as its own single-wrapper run: `/usr/local/bin/kukkiri restore IN -o OUT` (it holds the lock and
recovers Qwen) writes into a root:service-group 0730 scratch dir under STAGING (backend runs as the service user), and succeeds only if exit 0 AND the log holds
exactly one anchored `done: OUT (R of T frames restored, N s)` record for that OUT with 0 < R <= T. A clean zero (rc 0,
R = 0) is `skipped`, never a result. The chain restore+upscale is ONE wrapper run (`video-both INPUT`: one lock, one Qwen stop, one recovery). Its log must
hold the restore evidence (`Restored: <path>` + one anchored done record for that path, 0 < R <= T, dims/duration checked on
that file) and one valid upscale folder; if kukkiri's official preflight skip line is present instead, the wrapper upscaled
the original and the result says `restore_skipped`. Only the final out/upscale.mp4 is copied out.
STAGING/JOB is owned by the (untrusted) caller, so root never reads or deletes through caller-controlled paths: cleanup is
dirfd-relative on fixed names (no rmtree), and run snapshots in.mp4 into a root-owned private dir before ffprobe/wrapper.
"""
import json
import math
import os
import pwd
import re
import shutil
import socket
import stat
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time

STAGING = "/var/lib/video-service/staging"  # dedicated local dir, root-owned 0755; never NAS
UPSCALE_BIN = "/usr/local/bin/video-upscale"  # symlink to the shared wrapper
RESTORE_BIN = "/usr/local/bin/kukkiri"  # invoked only as `restore IN -o OUT`
BOTH_BIN = "/usr/local/bin/video-both"  # symlink to the shared wrapper: restore THEN 1080p upscale under one lock
SERVICE_USER = os.environ.get("VS_GPU_USER", "")  # owner the wrapper's output must have; host env (gpu.env), never in this repo
OUT_ROOT = f"/home/{SERVICE_USER}/video-output" if SERVICE_USER else ""  # the wrapper creates OUT_ROOT/upscale-XXXXXXXX here
ALLOWED = {("upscale",), ("restore",), ("restore", "upscale")}  # the chain is ONE wrapper run (video-both): one lock
DONE = re.compile(r"done: (.+) \(([0-9]{1,9}) of ([0-9]{1,9}) frames restored, [0-9]{1,9} s\)")
RUN_TIMEOUT = 216000  # 60 h of ACTIVE time: one full-length restore+upscale is ~31 h at measured rates; pause extends the deadline by paused time
GRACE = 300
RDIR = "/run/video-service"  # root-owned; the container only sees broker.sock, never these files
ACTIVE = RDIR + "/active.json"  # written by the RUN process: {"pgid", "started"}; one GPU job at a time => one fixed pair
CTL = RDIR + "/active.ctl"  # written by a `control` process (one process per connection): pause | resume | cancel
ACTIONS = ("pause", "resume", "cancel")
POLL = 0.5  # how often the running broker looks for CTL
JOB = re.compile(r"[0-9a-f]{32}")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


class Refused(Exception):
    pass


class Cancelled(Refused):
    """The operator (or a service stop) cancelled the run; run() turns it into a `cancelled` reply, never a result."""


class Skipped(Refused):
    """Wrapper succeeded but restored nothing (clean zero). Reported as skipped, never as a result."""


def _job_dir(job):
    if not isinstance(job, str) or not JOB.fullmatch(job):
        raise Refused("bad job id")
    return os.path.join(STAGING, job)


def parse_manifest(raw):
    try:
        m = json.loads(raw)
    except ValueError:
        raise Refused("manifest is not JSON")
    if not isinstance(m, dict) or set(m) != {"version", "job", "ops"} or m["version"] != 1:
        raise Refused("manifest must be exactly {version: 1, job, ops}")
    ops = m["ops"]
    if not isinstance(ops, list) or tuple(ops) not in ALLOWED:
        raise Refused("operation chain not available")
    _job_dir(m["job"])
    return m["job"], tuple(ops)


def prepare(job, uid, gid):
    _check_staging()
    d = _job_dir(job)
    os.mkdir(d, 0o700)  # fails if it exists
    os.chown(d, uid, gid)


def _open_staging():
    """fd of STAGING, verified on the fd itself: root-owned directory nobody else can write to."""
    fd = os.open(STAGING, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or st.st_mode & 0o022:
        os.close(fd)
        raise Refused("staging root not private")
    return fd


def _check_staging():
    os.close(_open_staging())


def _open_job(job, uid):
    """(staging fd, job dir fd) opened dirfd-relative with O_NOFOLLOW; the job dir must be owned by the caller."""
    _job_dir(job)
    sfd = _open_staging()
    try:
        jfd = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=sfd)
    except OSError:
        os.close(sfd)
        raise Refused("job dir missing or not a plain directory")
    if os.fstat(jfd).st_uid != uid:
        os.close(sfd), os.close(jfd)
        raise Refused("job dir missing or not owned by caller")
    return sfd, jfd


def _rm_regular(dfd, name):
    """Unlink the fixed child `name` of dfd if it is a regular file; refuse anything else. unlink never follows or recurses."""
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise Refused(f"refusing non-regular entry: {name}")
    os.unlink(name, dir_fd=dfd)


def cleanup(job, uid):
    """Remove exactly in.mp4, out/{.tmp,upscale.mp4,restore.mp4}, out and the job dir, all via dirfds under verified
    STAGING. No recursion: any other entry (or a swapped-in non-file) leaves the final rmdir failing, i.e. fail closed."""
    sfd, jfd = _open_job(job, uid)
    try:
        try:
            ofd = os.open("out", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=jfd)
        except FileNotFoundError:
            ofd = -1
        except OSError:
            raise Refused("out is not a plain directory")
        if ofd >= 0:
            try:
                for n in (".tmp", "upscale.mp4", "restore.mp4"):
                    _rm_regular(ofd, n)
            finally:
                os.close(ofd)
            os.rmdir("out", dir_fd=jfd)
        _rm_regular(jfd, "in.mp4")
        os.rmdir(job, dir_fd=sfd)
    finally:
        os.close(sfd), os.close(jfd)


def _snapshot(jfd, svc_gid):
    """Copy the caller's in.mp4 into a root-owned private dir and return its path. Root, ffprobe and the wrapper only ever
    read this copy, so the caller swapping in.mp4 (symlink, FIFO, other file) after this point changes nothing."""
    try:  # O_NONBLOCK: a planted FIFO must not hang the open; type is checked on the fd
        sfd = os.open("in.mp4", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=jfd)
    except OSError:
        raise Refused("input not openable as a plain file")
    priv = tempfile.mkdtemp(prefix=".in-", dir=STAGING)
    try:
        st = os.fstat(sfd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size == 0 or st.st_uid != os.fstat(jfd).st_uid:
            raise Refused("input is not a plain nonempty file owned by caller")
        os.chown(priv, os.geteuid(), svc_gid)
        os.chmod(priv, 0o750)  # service group may read, nobody may write
        dst = os.path.join(priv, "in.mp4")
        tfd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
        with os.fdopen(tfd, "wb") as t, os.fdopen(sfd, "rb", closefd=False) as f:
            shutil.copyfileobj(f, t, 1 << 20)
            os.fchown(t.fileno(), os.geteuid(), svc_gid)
        return priv, dst
    except BaseException:
        shutil.rmtree(priv, ignore_errors=True)
        raise
    finally:
        os.close(sfd)


def _service_ids():
    try:
        pw = pwd.getpwnam(SERVICE_USER)  # NSS lookup, same as getent
    except KeyError:
        raise Refused("service user missing")
    return pw.pw_uid, pw.pw_gid


def _atomic(path, text):
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _read_active():
    """pgid recorded in ACTIVE, or None if missing/garbled."""
    try:
        with open(ACTIVE) as f:
            pgid = json.load(f)["pgid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pgid if type(pgid) is int and pgid > 1 else None


def control(action):
    """Runs in its own short-lived broker process: hand the action to the RUN process through CTL (it polls every POLL s)."""
    if action not in ACTIONS:
        raise Refused("unknown control action")
    pgid = _read_active()
    try:
        if pgid is None:
            raise ProcessLookupError
        os.kill(pgid, 0)  # stale file from a dead run
    except ProcessLookupError:
        return {"ok": False, "error": "no active job", "no_active": True}
    _atomic(CTL, action)
    return {"ok": True}


def _wait(p):
    """Wait for the wrapper. Returns (log, timed_out, cancelled); never returns while it runs.
    The main thread keeps `communicate` (drains stdout, owns the timeout and its SIGTERM->GRACE->SIGKILL escalation, as
    before); a small thread polls CTL for pause/resume/cancel and signals the wrapper's whole group (wrapper + backend).
    Pause = SIGSTOP (Qwen untouched, the lock stays held) and extends the deadline by the paused time. Cancel and a service
    stop = SIGTERM (SIGCONT first if paused) so the wrapper's EXIT trap recovers Qwen; SIGKILL only after GRACE."""
    lock, done, stopped = threading.Lock(), threading.Event(), threading.Event()
    s = {"paused": False, "t0": 0.0, "extra": 0.0, "cancelled": False, "deadline": time.monotonic() + RUN_TIMEOUT}

    def sig(n):  # False = the group is already gone
        try:
            os.killpg(p.pid, n)
            return True
        except ProcessLookupError:
            return False

    def terminate():  # caller holds `lock`; a SIGSTOPped group would sit on a pending SIGTERM
        if s["paused"]:
            sig(signal.SIGCONT)
            s["paused"] = False
        return sig(signal.SIGTERM)

    def act(a):  # True only if this call cancelled the run
        with lock:
            if done.is_set() or s["cancelled"]:
                return False
            if a == "pause" and not s["paused"]:
                s["paused"], s["t0"] = sig(signal.SIGSTOP), time.monotonic()
            elif a == "resume" and s["paused"]:
                sig(signal.SIGCONT)
                s["paused"] = False
                gap = time.monotonic() - s["t0"]
                s["deadline"] += gap
                s["extra"] += gap
            elif a == "cancel":
                s["cancelled"] = terminate()  # False: it had already exited, so this was not a cancelled run
                return s["cancelled"]
            return False

    def watch():
        while not done.wait(POLL):
            a = None
            try:
                with open(CTL) as f:
                    a = f.read().strip()
                _unlink(CTL)
            except OSError:
                pass
            if stopped.is_set():
                a = "cancel"
            if a in ACTIONS and act(a) and not done.wait(GRACE):
                sig(signal.SIGKILL)  # only after SIGTERM had GRACE seconds to run the wrapper's trap
                return

    # A service stop must reach the wrapper (so its trap recovers Qwen) while we keep waiting for it to exit.
    prev = signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    w = threading.Thread(target=watch, daemon=True)
    try:
        _unlink(CTL)  # never act on a command left over from an earlier run
        try:
            _atomic(ACTIVE, json.dumps({"pgid": p.pid, "started": time.time()}))
        except OSError:
            pass  # no run dir: the run still works, it just cannot be controlled
        w.start()
        while True:
            with lock:
                paused, cancelled, left = s["paused"], s["cancelled"], s["deadline"] - time.monotonic()
            try:
                # paused or cancelled: no deadline (the watcher resumes, TERMs and finally KILLs; a pause moves the deadline)
                out = p.communicate(timeout=1 if paused else None if cancelled else max(left, 0))[0] or ""
                with lock:
                    return out, False, s["cancelled"]
            except subprocess.TimeoutExpired:
                with lock:  # this is THE deadline, unless a pause or cancel changed things while we were blocked
                    if s["paused"] or s["cancelled"] or (s["extra"] and time.monotonic() < s["deadline"]):
                        continue
                    terminate()  # let the wrapper's trap recover Qwen; KILL only after a grace period
                try:
                    return p.communicate(timeout=GRACE)[0] or "", True, False
                except subprocess.TimeoutExpired:
                    sig(signal.SIGKILL)
                    return p.communicate()[0] or "", True, False
    finally:
        done.set()
        if w.is_alive():
            w.join()
        if _read_active() == p.pid:  # never remove another run's record
            _unlink(ACTIVE)
        _unlink(CTL)
        signal.signal(signal.SIGTERM, prev)


def _output_folder(log):
    found = re.findall(r"^Output folder: (.*)$", log, re.M)
    if len(found) != 1 or not re.fullmatch(re.escape(OUT_ROOT) + r"/upscale-[0-9a-f]{8}", found[0]):
        raise Refused("wrapper did not report exactly one valid output folder")
    return found[0]


def _owned_dir(path, svc_uid):
    st = os.lstat(path)  # lstat: a symlink is never a directory here
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != svc_uid:
        raise Refused("output folder is not a directory owned by the service user")


def _copy_out(folder, name, svc_uid, d, uid, gid, final="upscale.mp4", dir_uid=None):
    """Validate the single mp4 in `folder` (dir owned by dir_uid, default svc_uid; file always svc_uid), copy it to
    d/out/`final` (no clobber) owned by the caller."""
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(dfd).st_uid != (svc_uid if dir_uid is None else dir_uid) or os.listdir(dfd) != [name]:
            raise Refused("output folder must hold exactly the expected mp4")
        try:
            sfd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError:
            raise Refused("output not openable as a plain file")
    finally:
        os.close(dfd)
    jfd = ofd = -1
    try:
        st = os.fstat(sfd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != svc_uid or st.st_size == 0:
            raise Refused("output is not a plain nonempty file owned by the service user")
        jfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)  # fds, so later renames by the caller can't redirect us
        os.mkdir("out", 0o755, dir_fd=jfd)  # fails if present; root-owned until the end so the caller cannot write in it
        ofd = os.open("out", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=jfd)
        tfd = os.open(".tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=ofd)
        with os.fdopen(tfd, "wb") as t, os.fdopen(sfd, "rb", closefd=False) as s:
            shutil.copyfileobj(s, t, 1 << 20)
            t.flush()
            os.fsync(t.fileno())
            os.fchown(t.fileno(), uid, gid)
        os.link(".tmp", final, src_dir_fd=ofd, dst_dir_fd=ofd, follow_symlinks=False)  # EEXIST = no clobber
        os.unlink(".tmp", dir_fd=ofd)
        res = os.stat(final, dir_fd=ofd, follow_symlinks=False)
        if not stat.S_ISREG(res.st_mode) or res.st_size != st.st_size or res.st_nlink != 1:
            raise Refused("staged result invalid")
        os.fchown(ofd, uid, gid)
    finally:
        for fd in (sfd, jfd, ofd):
            if fd >= 0:
                os.close(fd)


def _restored_counts(log, out):
    """(restored, total) from the single anchored done record for `out`; anything else fails closed."""
    lines = re.split(r"[\r\n]+", log)  # the tool's progress output is CR-delimited
    recs = [l for l in lines if l.startswith("done:")]
    m = DONE.fullmatch(recs[0]) if len(recs) == 1 else None
    if not m or m.group(1) != out:
        raise Refused("wrapper did not report exactly one valid done record for the expected output")
    restored, total = int(m.group(2)), int(m.group(3))
    if total == 0 or restored > total:
        raise Refused(f"invalid restored counts: {restored} of {total}")
    if restored == 0:
        raise Skipped(f"nothing restored (0 of {total} frames)")
    return restored, total


_SCAN = r": mosaic on [0-9]{1,3}\.[0-9]% of [0-9]{1,9} keyframes, genital on [0-9]{1,3}\.[0-9]%"  # gate.py's shared reason suffix
SKIP_LINE = re.compile(r"skipped: (?:already uncensored or restored \(already remastered" + _SCAN +
                       r"|nothing to restore \(nothing to remaster" + _SCAN + r")\)\. Use --skip-check to restore anyway\.")
RECOVERED = ["Starting HyperQwen again…", "HyperQwen is ready."]


def _preflight_skip(log):
    """The kind of the single official kukkiri preflight skip line, only if Qwen recovery is confirmed (last line) and no done record."""
    lines = [l for l in re.split(r"[\r\n]+", log) if l]
    skips = [l for l in lines if l.startswith("skipped:")]
    if len(skips) != 1 or not SKIP_LINE.fullmatch(skips[0]) or lines[-2:] != RECOVERED or any(l.startswith("done:") for l in lines):
        return None
    return skips[0].split(" (")[0][len("skipped: "):]


def _media(path):
    """(width, height, duration) of the first video stream via ffprobe; Refused unless it has a video track."""
    try:
        uid, gid = _service_ids()  # ffprobe parses untrusted media: never as root; local files only, no dref following
        r = subprocess.run(["/usr/bin/ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0",
                            "-print_format", "json", "-show_streams", "-show_format", "-i", path],
                           capture_output=True, text=True, timeout=120, env=ENV, cwd="/", check=False,
                           user=uid, group=gid, extra_groups=[], stdin=subprocess.DEVNULL)
        info = json.loads(r.stdout)
        v = next(s for s in info["streams"] if s.get("codec_type") == "video")
        return int(v["width"]), int(v["height"]), float(info["format"]["duration"])
    except (OSError, ValueError, KeyError, StopIteration, subprocess.TimeoutExpired):
        raise Refused("ffprobe found no usable video track")


def _check_restored(src, out):
    """Restored file must keep dimensions and (within max(0.5 s, 1%)) the duration of the source."""
    (sw, sh, sd), (w, h, d) = _media(src), _media(out)
    if not (math.isfinite(d) and d > 0 and math.isfinite(sd)) or (w, h) != (sw, sh) or abs(d - sd) > max(0.5, 0.01 * sd):
        raise Refused("restored video does not match source dimensions/duration")


def _restore(d, src, uid, gid, svc_uid, svc_gid):
    work = tempfile.mkdtemp(prefix=".restore-", dir=STAGING)  # random name, root-owned; the caller can't touch or swap it
    try:
        # root:service-group 0730: the backend (runuser -u SERVICE_USER) may traverse and create restored.mp4 (no listing), nobody else
        os.chown(work, os.geteuid(), svc_gid)
        os.chmod(work, 0o730)
        out = os.path.join(work, "restored.mp4")
        p = subprocess.Popen([RESTORE_BIN, "restore", src, "-o", out], cwd="/", env=ENV, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        log, timed_out, cancelled = _wait(p)  # the wrapper has exited from here on
        if cancelled:
            raise Cancelled("cancelled by operator")
        if timed_out:
            raise Refused("restore timed out")
        if p.returncode == 2 and not os.listdir(work) and (kind := _preflight_skip(log)):
            raise Skipped(kind)  # preflight declined; the wrapper recovered Qwen and wrote nothing
        if p.returncode != 0:
            raise Refused(f"wrapper exited {p.returncode}: {log[-300:]}")
        restored, total = _restored_counts(log, out)
        _check_restored(src, out)
        _copy_out(work, "restored.mp4", svc_uid, d, uid, gid, "restore.mp4", dir_uid=os.geteuid())
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {"ok": True, "ops": ["restore"], "output": "out/restore.mp4", "restored": restored, "total": total}


def run(job, ops, uid, gid):
    if tuple(ops) not in ALLOWED:
        raise Refused("operation chain not available")
    svc_uid, svc_gid = _service_ids()
    sfd, jfd = _open_job(job, uid)
    try:
        priv, src = _snapshot(jfd, svc_gid)
    finally:
        os.close(sfd), os.close(jfd)
    try:
        return _run(job, ops, uid, gid, src, svc_uid, svc_gid)
    except Cancelled:  # the cleanups in _run/_both/_restore have already run
        return {"ok": False, "cancelled": True, "error": "cancelled by operator"}
    finally:
        shutil.rmtree(priv, ignore_errors=True)


def _rm_owned(path, svc_uid):
    if path:
        try:
            _owned_dir(path, svc_uid)
            shutil.rmtree(path)
        except (Refused, OSError):
            pass


def _both(d, src, uid, gid, svc_uid, svc_gid):
    """restore+upscale in ONE wrapper run; validates the restore evidence and the upscale folder from that one log."""
    p = subprocess.Popen([BOTH_BIN, src], cwd="/", env=ENV, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    log, timed_out, cancelled = _wait(p)  # the wrapper has exited from here on
    rest = re.findall(r"^Restored: (.*)$", log, re.M)
    pat = re.escape(OUT_ROOT) + r"/both-[0-9a-f]{8}/restored\.mp4"
    rdir = os.path.dirname(rest[0]) if len(rest) == 1 and re.fullmatch(pat, rest[0]) else None
    folder = None
    try:
        try:
            folder = _output_folder(log)
        except Refused:
            if not timed_out and not cancelled and p.returncode == 0:
                raise
        if cancelled:  # no output validation; the finally below still removes whatever folders were reported
            raise Cancelled("cancelled by operator")
        if timed_out:
            raise Refused("restore+upscale timed out")
        if p.returncode != 0:
            raise Refused(f"wrapper exited {p.returncode}: {log[-300:]}")
        res = {"ok": True, "ops": ["restore", "upscale"], "output": "out/upscale.mp4"}
        if rest:
            if rdir is None:
                raise Refused("wrapper reported an invalid restored path")
            _owned_dir(rdir, svc_uid)
            st = os.lstat(rest[0])
            if not stat.S_ISREG(st.st_mode) or st.st_uid != svc_uid or st.st_size == 0:
                raise Refused("restored file is not a plain nonempty file owned by the service user")
            try:
                res["restored"], res["total"] = _restored_counts(log, rest[0])
            except Skipped:  # clean zero: the "restored" file is an unchanged copy; same fallback as a preflight skip
                res["restore_skipped"] = True
            _check_restored(src, rest[0])
            name = "restored_out.mp4"  # upscale names its output <input stem>_out.mp4; the input was restored.mp4
        else:
            lines = [l for l in re.split(r"[\r\n]+", log) if l]
            skips = [l for l in lines if l.startswith("skipped:")]
            if len(skips) != 1 or not SKIP_LINE.fullmatch(skips[0]) or any(l.startswith("done:") for l in lines):
                raise Refused("wrapper reported neither restore evidence nor the official restore skip")
            res["restore_skipped"] = True
            name = "in_out.mp4"  # the original (the broker's in.mp4 snapshot) was upscaled
        _owned_dir(folder, svc_uid)
        _copy_out(folder, name, svc_uid, d, uid, gid)
        return res
    finally:
        _rm_owned(folder, svc_uid)
        _rm_owned(rdir, svc_uid)


def _run(job, ops, uid, gid, src, svc_uid, svc_gid):
    d = _job_dir(job)
    if tuple(ops) == ("restore",):
        return _restore(d, src, uid, gid, svc_uid, svc_gid)
    if tuple(ops) == ("restore", "upscale"):
        return _both(d, src, uid, gid, svc_uid, svc_gid)
    p = subprocess.Popen([UPSCALE_BIN, "--1080p", src], cwd="/", env=ENV, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    log, timed_out, cancelled = _wait(p)  # the wrapper has exited from here on
    folder = None
    try:
        try:
            folder = _output_folder(log)
        except Refused:
            if timed_out or cancelled or p.returncode != 0:
                folder = None  # failure reason below is more useful
            else:
                raise
        if cancelled:
            raise Cancelled("cancelled by operator")
        if timed_out:
            raise Refused("upscale timed out")
        if p.returncode != 0:
            raise Refused(f"wrapper exited {p.returncode}: {log[-300:]}")
        _owned_dir(folder, svc_uid)
        _copy_out(folder, "in_out.mp4", svc_uid, d, uid, gid)  # basename = source stem + _out.mp4
    finally:
        if folder:
            try:
                _owned_dir(folder, svc_uid)
                shutil.rmtree(folder)
            except (Refused, OSError):
                pass
    return {"ok": True, "ops": list(ops), "output": "out/upscale.mp4"}


def _peer(fd=0):
    """(uid, gid) of the unix-socket peer on `fd`; must be the one configured non-root client uid."""
    allowed = os.environ.get("VS_BROKER_CLIENT_UID", "")
    s = socket.socket(fileno=os.dup(fd))
    try:
        _, uid, gid = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    finally:
        s.close()
    if not allowed.isdigit() or uid == 0 or uid != int(allowed):
        raise Refused("caller uid not authorized")
    return uid, gid


def handle(raw, uid, gid):
    """One request -> result dict. Raises Refused/OSError; accepts no paths, options or extra keys."""
    try:
        req = json.loads(raw)
        cmd = req.pop("cmd")
    except (ValueError, KeyError, AttributeError, TypeError):
        raise Refused("request must be a JSON object with cmd")
    if cmd == "run":
        job, ops = parse_manifest(json.dumps(req))
        return run(job, ops, uid, gid)
    if cmd in ("prepare", "cleanup") and set(req) == {"job"}:
        (prepare(req["job"], uid, gid) if cmd == "prepare" else cleanup(req["job"], uid))
        return {"ok": True}
    if cmd == "control" and set(req) == {"action"}:
        return control(req["action"])
    raise Refused("usage: prepare JOB | run | cleanup JOB | control ACTION")


def main(argv):
    try:
        if os.geteuid() != 0:
            raise Refused("must be root")
        if argv[1:] != ["serve"]:
            raise Refused("usage: serve (systemd socket activation only)")
        if not SERVICE_USER:
            raise Refused("VS_GPU_USER is not set (EnvironmentFile=/etc/video-service/gpu.env)")
        uid, gid = _peer()
        signal.alarm(30)  # a client that never sends its request line must not hold a process
        raw = sys.stdin.readline(4097)
        signal.alarm(0)
        if len(raw) > 4096:
            raise Refused("request too large")
        res = handle(raw, uid, gid)
    except (Refused, OSError, ValueError, TypeError) as e:
        res = {"ok": False, "error": str(e)[:300]}
        if isinstance(e, Skipped):
            res["skipped"] = True
    try:
        print(json.dumps(res), flush=True)
    except BrokenPipeError:  # client gone; the wrapper already finished and recovered
        pass
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
