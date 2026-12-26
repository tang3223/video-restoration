"""HPPC-local runtime transport (R5, R6): the container talks to the host broker over a unix socket; no SSH/SCP.

One job = `prepare` (broker makes STAGING/JOB owned by this process's uid), local copy of the read-only source into it,
ONE `run` (the host broker takes the shared GPU lock through ONE existing wrapper exactly once and recovers Qwen), local
copy of the result out, `cleanup`. Only `run` touches the GPU. The socket is root-owned host infrastructure (systemd
socket unit, peer-uid checked by the broker); this process needs no sudo, privilege, Docker socket or GPU device.
Restore is a single-op job that needs a positive restored count from the broker. `both` is ONE job with
ops=["restore","upscale"] (one broker `run`, one wrapper, one lock); it needs the same positive count unless the broker
reports `restore_skipped` (the original was upscaled instead).
"""
import json
import os
import re
import shutil
import socket
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .media import MediaError

_STAGING = re.compile(r"/[A-Za-z0-9_./-]+")
BROKER_RUN_MAX = 216300  # broker's own RUN_TIMEOUT + GRACE; the client must outwait it so it never cleans up mid-run


@dataclass(frozen=True)
class HppcConfig:
    socket: Path  # broker unix socket, bind-mounted from the host
    staging: str  # host staging dir bind-mounted at the SAME path; not NAS

    def __post_init__(self):
        if not self.socket.is_absolute():
            raise ValueError("hppc socket must be an absolute path")
        if not _STAGING.fullmatch(self.staging) or ".." in self.staging.split("/") or self.staging.startswith("/mnt"):
            raise ValueError("hppc staging must be a plain absolute path outside the NAS")

    @classmethod
    def from_json(cls, raw: str) -> "HppcConfig":
        d = json.loads(raw)
        return cls(Path(d["socket"]), d["staging"])


class HostOwnedSession:
    """The broker holds the lock/Qwen handoff inside its single `run` call, so there is nothing to enter here."""

    @contextmanager
    def session(self):
        yield


def _copy(src: Path, dst: Path) -> None:
    """Regular file -> new file (O_EXCL, no symlinks either side); the caller's source is only read."""
    sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        dfd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(sfd, "rb", closefd=False) as s, os.fdopen(dfd, "wb") as d:
            shutil.copyfileobj(s, d, 1 << 20)
            d.flush()
            os.fsync(d.fileno())
    finally:
        os.close(sfd)


def _rpc(path: Path, req: dict, timeout: float, connect=None, unbounded: bool = False) -> dict | None:
    """One request line, one JSON reply line. `timeout` bounds connect and (unless `unbounded`) every recv.
    unbounded = block for the reply until the broker answers or closes the socket: a paused job may legitimately outlast
    BROKER_RUN_MAX, and a dead broker process closes its end (EOF, seen immediately), so a finite recv timeout buys nothing."""
    try:
        if connect:
            s = connect(str(path), timeout)
        else:
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(timeout)
            s.connect(str(path))
        with s:
            if unbounded:
                s.settimeout(None)
            s.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while len(buf) < 65536 and (chunk := s.recv(4096)):
                buf += chunk
        res = json.loads(buf.decode().strip().splitlines()[-1])
        return res if isinstance(res, dict) else None
    except (OSError, ValueError, IndexError):  # includes socket timeouts
        return None


def send_control(socket_path: Path, action: str, timeout: float = 10, connect=None) -> dict | None:
    """Ask the host broker to cancel/pause/resume its single active run. None = broker unreachable/no parsable reply."""
    return _rpc(socket_path, {"cmd": "control", "action": action}, timeout, connect)


class _HppcJob:
    def __init__(self, cfg: HppcConfig, connect=None):
        self.cfg, self.connect = cfg, connect  # connect(path, timeout) -> socket; injectable for tests

    def _call(self, req: dict, timeout: float, unbounded: bool = False) -> dict | None:
        """One request line, one JSON reply line. None = no parsable reply (broker down, refused, malformed)."""
        return _rpc(self.cfg.socket, req, timeout, self.connect, unbounded)

    def _job(self, ops: list[str], src: Path, dst: Path, timeout: float) -> bool:
        """One prepare/copy-in/run/copy-out/cleanup cycle. False = restore skipped by the broker: for a restore-only job
        nothing is downloaded; for restore+upscale the upscaled ORIGINAL is downloaded."""
        op, chain = ops[-1], len(ops) > 1  # the broker stages the last op's result as out/<op>.mp4
        if dst.exists() or dst.is_symlink():
            raise MediaError(f"refusing to overwrite {dst.name}", "output_conflict")
        job = uuid.uuid4().hex
        jdir = Path(self.cfg.staging, job)
        cleanup = True
        try:
            r = self._call({"cmd": "prepare", "job": job}, 60)
            if not r or r.get("ok") is not True:
                raise MediaError(f"hppc prepare failed: {(r or {}).get('error', 'no reply from host broker')}"[:300],
                                 "transport_failed")
            try:
                _copy(src, jdir / "in.mp4")
            except OSError as e:
                raise MediaError(f"hppc upload failed: {e.strerror}", "transport_failed")
            res = self._call({"cmd": "run", "version": 1, "job": job, "ops": ops}, max(timeout, BROKER_RUN_MAX) + 600,
                             unbounded=True)  # pause can outlast any fixed timeout; broker death is EOF
            if res is None:
                cleanup = False  # outcome unknown: the wrapper may still be running; never delete under it
                raise MediaError(f"host {op} failed: no result from host broker", f"{op}_failed")
            if res.get("cancelled") is True:  # the wrapper has exited (Qwen recovered): cleanup below is safe
                raise MediaError("cancelled by operator", "cancelled")
            if ops == ["restore"] and res.get("skipped") is True and res.get("ok") is False:
                return False
            if res.get("ok") is not True:
                raise MediaError(f"host {op} failed: {str(res.get('error'))[:300]}", f"{op}_failed")
            restored = True
            if chain and res.get("restore_skipped") is True:
                restored = False
            elif "restore" in ops:  # re-check the broker's evidence here; never trust a bare ok
                n, t = res.get("restored"), res.get("total")
                if not all(type(x) is int for x in (n, t)) or not 0 < n <= t:
                    raise MediaError(f"host restore reported no positive restored count: {n!r} of {t!r}", "restore_failed")
            try:
                _copy(jdir / "out" / f"{op}.mp4", dst)
            except OSError as e:
                if not isinstance(e, FileExistsError):  # an existing file is not ours to remove
                    dst.unlink(missing_ok=True)  # never leave a partial file at the job output path
                raise MediaError(f"hppc download failed: {e.strerror}", "transport_failed")
            return restored
        finally:
            if cleanup:  # best effort; a leftover staging dir is harmless and never reused
                self._call({"cmd": "cleanup", "job": job}, 60)


class HppcUpscaler(_HppcJob):
    def upscale(self, src: Path, dst: Path, timeout: float) -> None:
        self._job(["upscale"], src, dst, timeout)


class HppcRestorer(_HppcJob):
    def restore(self, src: Path, dst: Path, timeout: float) -> bool:
        return self._job(["restore"], src, dst, timeout)


class HppcBoth(_HppcJob):
    def both(self, src: Path, dst: Path, timeout: float) -> bool:
        """Restore then upscale in one host job; True = restored, False = restore skipped (original upscaled)."""
        return self._job(["restore", "upscale"], src, dst, timeout)
