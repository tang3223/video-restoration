"""Web-playback conversion (R4): probe, classify, stream-copy/AAC convert, verify, publish without clobbering.

Only local subprocesses with explicit argv and timeouts. Video is never re-encoded here: NVENC is not wired yet,
and there is no CPU fallback, so incompatible video fails visibly.
"""
import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .adapter import output_name

if TYPE_CHECKING:  # runtime import would be circular: config -> hppc -> media
    from .config import Config

MOV = "mov,mp4,m4a,3gp,3g2,mj2"
# Container demuxers we accept. Rejects playlist/script-like inputs (concat, hls, ...) that reference other files.
ALLOWED_FORMATS = {MOV, "matroska,webm", "avi", "mpegts", "asf"}
# Demuxer is forced from the file suffix BEFORE probing (`-f` before `-i` disables format autodetection), so
# a playlist/script disguised as media is never parsed by another demuxer. Limit: a file whose content does not
# match its suffix fails to open instead of being sniffed; rename it or extend this table.
SUFFIX_FORMAT = {".mp4": MOV, ".m4v": MOV, ".mov": MOV, ".m4a": MOV, ".3gp": MOV, ".mkv": "matroska,webm",
                 ".webm": "matroska,webm", ".avi": "avi", ".ts": "mpegts", ".m2ts": "mpegts", ".wmv": "asf",
                 ".asf": "asf"}
# Local files only; blocks network references inside the media.
NO_NET = ["-protocol_whitelist", "file"]


def input_args(path: Path) -> list[str]:
    """Input options for ffprobe/ffmpeg. `-enable_drefs 0` (documented mov demuxer option, default off in
    FFmpeg 8/9) is given explicitly and only for the MOV family: other demuxers reject unknown options."""
    fmt = SUFFIX_FORMAT.get(path.suffix.lower())
    if not fmt:
        raise MediaError(f"unsupported file type: {path.suffix or '(no suffix)'}", "unsupported_container")
    return [*NO_NET, "-f", fmt.split(",")[0], *(["-enable_drefs", "0"] if fmt == MOV else [])]


class MediaError(Exception):
    def __init__(self, msg: str, outcome: str | None = None):
        super().__init__(msg)
        self.outcome = outcome


def _run(argv: list[str], timeout: float) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{Path(argv[0]).name} timed out after {timeout:g}s", "timeout")
    except OSError as e:
        raise MediaError(f"cannot run {argv[0]}: {e}", "tool_error")
    if p.returncode:
        raise MediaError(f"{Path(argv[0]).name} failed: {p.stderr.decode(errors='replace')[-300:].strip()}",
                         "tool_error")
    return p.stdout.decode(errors="replace")


def probe(cfg: "Config", path: Path) -> dict:
    out = _run([cfg.ffprobe, "-v", "error", *input_args(path), "-print_format", "json", "-show_format", "-show_streams",
                str(path)], cfg.probe_timeout)
    info = json.loads(out)
    if info["format"]["format_name"] not in ALLOWED_FORMATS:
        raise MediaError(f"unsupported container: {info['format']['format_name']}", "unsupported_container")
    return info


def atoms(path: Path) -> list[str]:
    """Top-level MP4 box types in file order."""
    size, pos, out = path.stat().st_size, 0, []
    with open(path, "rb") as f:
        while pos + 8 <= size:
            f.seek(pos)
            h = f.read(8)
            n = int.from_bytes(h[:4], "big")
            if n == 1:
                n = int.from_bytes(f.read(8), "big")
            elif n == 0:
                n = size - pos
            out.append(h[4:].decode("latin1"))
            if n < 8:
                break
            pos += n
    return out


def fast_start(a: list[str]) -> bool:
    return a[:1] == ["ftyp"] and "moov" in a and "mdat" in a and a.index("moov") < a.index("mdat")


def classify(info: dict, src: Path) -> str:
    """Return 'skip' | 'remux' | 'audio_aac', or raise MediaError (unsupported track / video re-encode)."""
    bad, need_video, need_audio, n_video = [], False, False, 0
    for s in info["streams"]:
        t, c = s.get("codec_type"), s.get("codec_name")
        if t == "video" and not s.get("disposition", {}).get("attached_pic"):
            n_video += 1
            need_video |= not (c == "h264" and s.get("pix_fmt") == "yuv420p")
        elif t == "audio":
            need_audio |= c != "aac"
        elif not (t == "subtitle" and c == "mov_text"):
            # shortcut: subtitle conversion policy undecided (spec), so anything but mov_text is rejected, not dropped.
            bad.append(f"#{s['index']} {t}/{c}")
    if bad:
        raise MediaError("unsupported track(s), refusing to drop them: " + ", ".join(bad), "unsupported_track")
    if not n_video:
        raise MediaError("no video stream", "unsupported_track")
    if need_video:
        raise MediaError("video re-encode required but NVENC is not wired yet; no CPU fallback",
                         "video_reencode_required")
    if need_audio:
        return "audio_aac"
    mp4 = (src.suffix.lower() in (".mp4", ".m4v") and "mp4" in info["format"]["format_name"]
           and info["format"].get("tags", {}).get("major_brand", "").strip() != "qt")
    return "skip" if mp4 and fast_start(atoms(src)) else "remux"


def verify(cfg: "Config", src_info: dict, out: Path) -> None:
    info = probe(cfg, out)
    d0, d1 = float(src_info["format"]["duration"]), float(info["format"]["duration"])
    if abs(d0 - d1) > max(0.5, 0.01 * d0):
        raise MediaError(f"duration mismatch: source {d0:.2f}s, output {d1:.2f}s", "verify_failed")
    types = lambda i: [s["codec_type"] for s in i["streams"]]  # noqa: E731
    if types(info) != types(src_info):
        raise MediaError(f"track mismatch: source {types(src_info)}, output {types(info)}", "verify_failed")
    for a, b in zip(src_info["streams"], info["streams"]):
        t = a["codec_type"]
        if t == "video" and (b["codec_name"], b["pix_fmt"], b["width"], b["height"]) != (
                "h264", "yuv420p", a["width"], a["height"]):
            raise MediaError("video properties changed or not H.264 yuv420p", "verify_failed")
        if t == "audio" and b["codec_name"] != "aac":
            raise MediaError("audio is not AAC", "verify_failed")
        if t == "subtitle" and b["codec_name"] != "mov_text":
            raise MediaError("subtitle track not preserved", "verify_failed")
    if not fast_start(atoms(out)):
        raise MediaError("output is not Fast Start (moov must precede mdat)", "verify_failed")


def convert_web(cfg: "Config", src: Path, job_dir: Path, set_stage: Callable[[str], None]) -> tuple[str, Path | None]:
    """Returns (outcome, published path or None for skip). Source is only read."""
    set_stage("probe")
    info = probe(cfg, src)
    outcome = classify(info, src)
    if outcome == "skip":
        return outcome, None
    job_dir.mkdir(parents=True, exist_ok=True)
    final = job_dir / output_name(src, "web")
    tmp = job_dir / f".partial-{final.name}"
    try:
        set_stage("convert")
        tmp.unlink(missing_ok=True)  # our own leftover only
        # Only non-AAC audio is transcoded; per-audio-stream overrides (-c:a:N, N = audio ordinal) keep AAC as copy.
        audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
        aac = [a for i, s in enumerate(audio) if s.get("codec_name") != "aac" for a in (f"-c:a:{i}", "aac")]
        _run([cfg.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *input_args(src), "-i", str(src),
              "-map", "0", "-c", "copy", *aac, "-movflags", "+faststart", "-f", "mp4", str(tmp)], cfg.convert_timeout)
        set_stage("verify")
        try:
            verify(cfg, info, tmp)
        except (KeyError, ValueError) as e:  # malformed probe output
            raise MediaError(f"verification could not read output properties: {e!r}", "verify_failed")
        set_stage("publish")
        try:
            os.link(tmp, final)  # atomic and fails if `final` exists: never overwrites
        except FileExistsError:
            raise MediaError(f"output already exists, not overwriting: {final.name}", "output_conflict")
    finally:
        tmp.unlink(missing_ok=True)
    return outcome, final
