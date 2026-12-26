"""Folder scans (R2/R3): bounded inventory, source identity, 32 midpoint frames, injected detector.

Scans only read sources and write frames under work_dir; they never enqueue jobs.
"""
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Protocol

from psycopg.types.json import Jsonb

from .config import Config
from .db import connect
from .media import MediaError, _run, classify, input_args, probe
from .paths import VIDEO_EXTS, PathError, resolve_dir, resolve_source

SAMPLES = 32
BATCH_FRAMES = 32  # frames per detect_batch call; bounds live PNGs and GPU batch size
CHUNK = 1 << 20
# Centered 640x640 letterbox for the detector (PNG decodes to the same pixels as its bgr24). R4a: content is only ever
# shrunk to fit, never enlarged; the box is capped at the source size, and pad grows the canvas, not the content.
FRAME_VF = "scale='min(640,iw)':'min(640,ih)':force_original_aspect_ratio=decrease,pad=640:640:(ow-iw)/2:(oh-ih)/2"


class Detector(Protocol):
    name: str
    available: bool
    reason: str | None

    def detect(self, frame: Path) -> bool: ...
    # Optional: detect_batch(frames: list[Path]) -> list[bool], one bool per frame, preferred when present.


class UnavailableDetector:
    """Default (VS_KUKKIRI_ENABLED false): every scan item is reported inconclusive and no frame is decoded."""
    name, available, reason = "kukkiri", False, "disabled: VS_KUKKIRI_ENABLED is not true"

    def detect(self, frame: Path) -> bool:
        raise RuntimeError(self.reason)


class ScanLimit(Exception):
    pass


class StaleSource(Exception):
    outcome = "stale_source"


def timestamps(duration: float) -> list[float]:
    return [duration * (j + 0.5) / SAMPLES for j in range(SAMPLES)]


def identity(path: Path) -> dict:
    """size, mtime_ns, inode and a hash of the size plus first/middle/last 1 MiB. Never follows a final symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PathError("not a regular file")
        h = hashlib.sha256(str(st.st_size).encode())
        for off in sorted({0, max(0, st.st_size // 2 - CHUNK // 2), max(0, st.st_size - CHUNK)}):
            f.seek(off)
            h.update(f.read(CHUNK))
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "inode": st.st_ino, "sample_hash": h.hexdigest()}


def inventory(cfg: Config, root: Path, start: Path) -> list[str]:
    """Root-relative video paths under `start`. Symlinks (files and dirs) are skipped, never followed."""
    found, entries, stack = [], 0, [(start, 0)]
    while stack:
        d, depth = stack.pop()
        with os.scandir(d) as it:
            for e in it:
                entries += 1
                if entries > cfg.scan_max_entries:
                    raise ScanLimit(f"more than {cfg.scan_max_entries} directory entries")
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    if depth + 1 > cfg.scan_max_depth:
                        raise ScanLimit(f"directory deeper than {cfg.scan_max_depth} levels")
                    stack.append((Path(e.path), depth + 1))
                elif e.is_file(follow_symlinks=False) and Path(e.name).suffix.lower() in VIDEO_EXTS:
                    found.append(Path(e.path).relative_to(root).as_posix())
                    if len(found) > cfg.scan_max_files:
                        raise ScanLimit(f"more than {cfg.scan_max_files} video files")
    return sorted(found)


def summarize(info: dict, src: Path) -> dict:
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    try:
        web = classify(info, src)
    except MediaError as e:
        web = e.outcome
    return {"format": info["format"]["format_name"],
            "video": {k: v.get(k) for k in ("codec_name", "width", "height", "pix_fmt")},
            "audio": [s.get("codec_name") for s in streams if s.get("codec_type") == "audio"],
            "subtitles": [s.get("codec_name") for s in streams if s.get("codec_type") == "subtitle"],
            "web": web}


def examine(cfg: Config, detector: Detector, src: Path, tmp: Path) -> dict:
    """Probe and sample one file. Anything short of 32 decoded frames and no hit is inconclusive."""
    r = {"identity": None, "duration": None, "meta": None, "decoded": 0, "positive": 0, "errors": []}
    try:
        r["identity"] = identity(src)
        info = probe(cfg, src)
        r["meta"] = summarize(info, src)
        r["duration"] = float(info["format"].get("duration") or 0)
        if r["duration"] <= 0:
            raise MediaError("no usable duration", "tool_error")
    except Exception as e:
        r["errors"].append(str(e))
        return r
    if not detector.available:  # truthful: nothing was decoded or judged
        r["errors"].append(f"detector unavailable: {detector.reason}")
        return r
    frames: list[tuple[int, Path]] = []  # (sample index, decoded PNG); at most BATCH_FRAMES live at once
    try:
        for j, t in enumerate(timestamps(r["duration"])):
            frame = tmp / f"f{j:02d}.png"
            try:
                # Sequential, single-threaded CPU decode, one frame at a time, per-frame timeout.
                _run([cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1", "-ss", f"{t:.3f}",
                      *input_args(src), "-i", str(src), "-map", "0:v:0", "-frames:v", "1", "-an", "-sn", "-dn",
                      "-vf", FRAME_VF, "-y", str(frame)], cfg.frame_timeout)
                if not frame.is_file() or frame.stat().st_size == 0:
                    raise MediaError(f"no frame at {t:.3f}s", "tool_error")
            except Exception as e:
                r["errors"].append(f"frame {j}: {e}")
                frame.unlink(missing_ok=True)
                continue
            r["decoded"] += 1
            frames.append((j, frame))
            if len(frames) == BATCH_FRAMES:
                _classify(detector, frames, r)
                frames = []
        _classify(detector, frames, r)
    finally:
        for _, f in frames:
            f.unlink(missing_ok=True)
    return r


def _classify(detector: Detector, frames: list[tuple[int, Path]], r: dict) -> None:
    """Run the detector on one chunk, then delete its frames. Any batch error/malformed output counts no positives."""
    if not frames:
        return
    try:
        if hasattr(detector, "detect_batch"):  # one model call for the whole chunk
            out = detector.detect_batch([f for _, f in frames])
            if not isinstance(out, list) or len(out) != len(frames) or not all(isinstance(x, bool) for x in out):
                raise RuntimeError("detector returned a malformed batch result")
            r["positive"] += sum(out)
        else:  # per-frame fallback for simple adapters
            for j, f in frames:
                try:
                    r["positive"] += bool(detector.detect(f))
                except Exception as e:
                    r["errors"].append(f"frame {j} detector: {e}")
    except Exception as e:
        r["errors"].append(f"frames {frames[0][0]}-{frames[-1][0]} detector: {e}")
    finally:
        for _, f in frames:
            f.unlink(missing_ok=True)


def judge(r: dict, prior: bool) -> tuple[str, str, list[str]]:
    """(finding, recommendation, reasons). No resolution thresholds are approved, so everything is 'review'."""
    if r["positive"]:
        finding = "detected"
    elif r["decoded"] == SAMPLES and not r["errors"]:
        finding = "not_detected"
    else:
        finding = "inconclusive"
    reasons = ["resolution/upscale thresholds are undecided"]
    if finding == "detected":
        reasons.append("positive frame(s): restoration likely needed")
    if finding == "not_detected":
        reasons.append("a negative is not proof of no mosaic or of prior restoration")
    if finding == "inconclusive":
        reasons.append("incomplete or unavailable detection")
    if prior and finding != "detected":
        reasons.append("an earlier scan was positive for this source")
    return finding, "review", reasons


def run_scan_one(cfg: Config, detector: Detector) -> bool:
    """Claim and run one queued scan. Returns False if none was queued."""
    with connect(cfg.database_url) as c:
        scan = c.execute(
            "UPDATE scans SET status='running', updated_at=now() WHERE id = (SELECT id FROM scans"
            " WHERE status='queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING id, root_id, rel_path"
        ).fetchone()
        if scan is None:
            return False
        sid = scan["id"]
        try:
            root = cfg.roots[scan["root_id"]]
            rels = inventory(cfg, root, resolve_dir(cfg.roots, scan["root_id"], scan["rel_path"]))
            with c.transaction():
                for rel in rels:
                    c.execute("INSERT INTO scan_items (scan_id, rel_path) VALUES (%s,%s)", (sid, rel))
            if rels and hasattr(detector, "prepare"):  # lazy detector init, in the worker, never at API startup
                detector.prepare()
            scan_tmp = cfg.work_dir / "scans" / str(sid)
            scan_tmp.mkdir(parents=True, exist_ok=True)
            for item in c.execute("SELECT id, rel_path FROM scan_items WHERE scan_id=%s ORDER BY id",
                                  (sid,)).fetchall():
                try:
                    src = resolve_source(cfg.roots, scan["root_id"], item["rel_path"])
                    with tempfile.TemporaryDirectory(dir=scan_tmp) as tmp:
                        r = examine(cfg, detector, src, Path(tmp))
                except Exception as e:  # PathError etc.: the item is inconclusive, the scan continues
                    r = {"identity": None, "duration": None, "meta": None, "decoded": 0, "positive": 0,
                         "errors": [str(e)]}
                h = (r["identity"] or {}).get("sample_hash")
                prior = bool(h) and c.execute(
                    "SELECT EXISTS (SELECT 1 FROM scan_items i JOIN scans s ON s.id=i.scan_id"
                    " WHERE i.finding='detected' AND i.scan_id<%s AND ((s.root_id=%s AND i.rel_path=%s)"
                    " OR i.identity->>'sample_hash'=%s)) AS p", (sid, scan["root_id"], item["rel_path"], h)
                ).fetchone()["p"]
                finding, rec, reasons = judge(r, prior)
                c.execute(
                    "UPDATE scan_items SET status='done', finding=%s, identity=%s, duration=%s, meta=%s,"
                    " frames_decoded=%s, frames_positive=%s, error=%s, prior_positive=%s, recommendation=%s,"
                    " reasons=%s WHERE id=%s",
                    (finding, Jsonb(r["identity"]), r["duration"], Jsonb(r["meta"]), r["decoded"], r["positive"],
                     "; ".join(r["errors"][:5]) or None, prior, rec, Jsonb(reasons), item["id"]))
            counts = c.execute(
                "SELECT count(*) AS files, count(*) FILTER (WHERE finding='detected') AS detected,"
                " count(*) FILTER (WHERE finding='not_detected') AS not_detected,"
                " count(*) FILTER (WHERE finding='inconclusive') AS inconclusive,"
                " count(*) FILTER (WHERE error IS NOT NULL) AS with_errors"
                " FROM scan_items WHERE scan_id=%s", (sid,)).fetchone()
            c.execute("UPDATE scans SET status='completed', counts=%s, updated_at=now() WHERE id=%s",
                      (Jsonb(counts), sid))
        except Exception as e:  # visible failure; partial items stay, scan cannot back a batch
            c.execute("UPDATE scans SET status='failed', error=%s, updated_at=now() WHERE id=%s", (str(e), sid))
    return True
