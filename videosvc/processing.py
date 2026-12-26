"""Phase 4 orchestration (R1, R4, R5, R6): restore -> verify -> upscale -> verify -> web check -> publish.

The adapter only orchestrates. Real restoration/upscaling and the host GPU arbitration are injected, and no production
implementation exists yet: the defaults below raise NotConfigured so a real-mode job fails visibly instead of faking work.
No CPU/Vulkan fallback exists here; video is never encoded by this module.
"""
import math
import os
import shutil
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, ContextManager, Protocol

from .adapter import FakeAdapter, output_name
from .config import Config
from .hppc import HostOwnedSession, HppcBoth, HppcRestorer, HppcUpscaler
from .media import MediaError, convert_web, probe

OPS = {"restore": ["restore"], "upscale": ["upscale"], "both": ["restore", "upscale"]}


class NotConfigured(MediaError):
    def __init__(self, what: str):
        super().__init__(f"{what} is not configured; real processing is unavailable", "not_configured")


class RestorationBackend(Protocol):
    def restore(self, src: Path, dst: Path, timeout: float) -> bool:
        """Write the restored video to `dst` (a new path in an isolated job dir) and return True.
        Return False when restoration was skipped (nothing restored). Never touch `src`. Subprocesses: explicit argv,
        the given timeout, no shell. Raise on failure."""


class UpscaleBackend(Protocol):
    def upscale(self, src: Path, dst: Path, timeout: float) -> None:
        """CUDA-only trtvideo (TensorRT) upscale of `src` (below 1080p) by k = rule_scale(height) (2×, 4×, or chained
        passes such as 4× then 2×) to exactly (k·W, k·H), into new path `dst`. No FFmpeg resize, no CPU/Vulkan fallback:
        raise instead."""


class BothBackend(Protocol):
    def both(self, src: Path, dst: Path, timeout: float) -> bool:
        """Restore then trtvideo integer-scale upscale (k = rule_scale(height)) in ONE host job (one lock,
        one Qwen handoff), writing the final video to new path `dst`. Return True if restoration was applied; False if it was skipped and the original was upscaled."""


class GpuSessionProvider(Protocol):
    def session(self) -> ContextManager[None]:
        """GPU-session protocol. Entering MUST: take the shared host GPU lock, stop HyperQwen, and verify its GPU
        allocation is released; raise (GpuSession failure) otherwise. Exiting, on success AND failure, MUST: verify
        all GPU workers exited, recover HyperQwen, verify its health; raise if it cannot. One session spans every
        AI stage of a job. An environment variable is not proof of any of this, so none is consulted."""


class NotConfiguredBackend:
    def restore(self, src, dst, timeout):
        raise NotConfigured("restoration backend")

    def upscale(self, src, dst, timeout):
        raise NotConfigured("upscale backend")


class NotConfiguredGpuSession:
    @contextmanager
    def session(self):
        raise NotConfigured("GPU session provider")
        yield  # pragma: no cover


def rule_scale(h: int) -> int:
    """R4a: total integer upscale for height `h`: greedy 2× (when it reaches 1080) else 4× passes. 1 for h >= 1080."""
    if h <= 0:
        raise ValueError(f"invalid height: {h}")
    k = 1
    while h * k < 1080:
        k *= 2 if 2 * h * k >= 1080 else 4
    return k


def validate_video(cfg: Config, path: Path, ref: dict, to_1080p: bool = False) -> dict:
    """ffprobe `path` against `ref`: non-empty real file, finite positive durations in line, exactly the same track-type
    counts (no loss or additions), and every video stream either the same size (restore) or, with `to_1080p`, exactly
    the R4a integer multiple (k·W, k·H) with k = rule_scale(H) of the reference stream."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise MediaError(f"backend produced no non-empty output file: {path.name}", "invalid_output")
    info = probe(cfg, path)
    try:
        d0, d1 = float(ref["format"]["duration"]), float(info["format"]["duration"])
        types = lambda i: Counter(s["codec_type"] for s in i["streams"])  # noqa: E731
        sizes = lambda i: [(int(s["width"]), int(s["height"])) for s in i["streams"] if s["codec_type"] == "video"]  # noqa: E731
        t0, t1, s0, s1 = types(ref), types(info), sizes(ref), sizes(info)
    except (KeyError, ValueError, TypeError) as e:
        raise MediaError(f"output is not a valid video: {e!r}", "invalid_output")
    if not t1["video"] or any(w <= 0 or h <= 0 for w, h in s1):
        raise MediaError("output is not a valid video (no video or empty dimensions)", "invalid_output")
    if not (math.isfinite(d0) and math.isfinite(d1) and d0 > 0 and d1 > 0):
        raise MediaError(f"duration is not finite and positive: input {d0}, output {d1}", "invalid_output")
    if abs(d0 - d1) > max(0.5, 0.01 * d0):
        raise MediaError(f"duration mismatch: input {d0:.2f}s, output {d1:.2f}s", "verify_failed")
    if t0 != t1:
        raise MediaError(f"track types changed: input {dict(t0)}, output {dict(t1)}", "verify_failed")
    if to_1080p:
        ok = len(s0) == len(s1) and all(h0 > 0 and (w1, h1) == (rule_scale(h0) * w0, rule_scale(h0) * h0)
                                        for (w0, h0), (w1, h1) in zip(s0, s1))
    else:
        ok = s1 == s0
    if not ok:
        raise MediaError(f"video size is not {'the expected integer upscale' if to_1080p else 'unchanged'}: {s0} -> {s1}",
                         "verify_failed")
    return info


class RealProcessingAdapter:
    """Same `run` contract as FakeAdapter. Output goes to `job_dir`, never next to or over the source."""

    def __init__(self, cfg: Config, restorer: RestorationBackend | None = None, upscaler: UpscaleBackend | None = None,
                 gpu: GpuSessionProvider | None = None, operations=frozenset(OPS), both: BothBackend | None = None):
        self.cfg, self.operations = cfg, operations
        self.restorer = restorer or NotConfiguredBackend()
        self.upscaler = upscaler or NotConfiguredBackend()
        self.gpu = gpu or NotConfiguredGpuSession()
        self.both = both  # optional single-host-job restore+upscale; without it `both` runs the two backends in sequence

    def run(self, src: Path, operation: str, job_dir: Path, set_stage: Callable[[str], None]) -> Path:
        cfg = self.cfg
        if operation not in OPS:
            raise MediaError(f"unsupported operation: {operation}", "unsupported_operation")
        if operation not in self.operations:
            raise NotConfigured(f"operation {operation}")
        name = output_name(src, operation)  # `-U` for restore/both only
        final = job_dir / name
        if final.exists():  # fail before taking the GPU; the link below stays the atomic guard
            raise MediaError(f"output already exists, not overwriting: {name}", "output_conflict")
        set_stage("probe")
        cur, cur_info = src, probe(cfg, src)
        if "upscale" in OPS[operation]:  # no GPU/session for a source that needs no upscale (downscale is a separate feature)
            heights = [int(s["height"]) for s in cur_info["streams"] if s.get("codec_type") == "video"]
            if not heights or max(heights) >= 1080:
                raise MediaError("upscale not needed: source is already 1080p or taller" if heights else "no video stream",
                                 "upscale_not_needed" if heights else "invalid_input")
        job_dir.mkdir(parents=True, exist_ok=True)
        stage = job_dir / ".stage"
        shutil.rmtree(stage, ignore_errors=True)  # our own leftover only
        try:
            set_stage("gpu_session")
            with self.gpu.session():  # one session for all AI stages
                if operation == "both" and self.both:
                    set_stage("both")
                    dst = stage / "both" / name
                    dst.parent.mkdir(parents=True)
                    restored = self.both.both(src, dst, cfg.restore_timeout + cfg.upscale_timeout)
                    set_stage("verify_both")
                    cur = dst
                    validate_video(cfg, dst, cur_info, to_1080p=True)  # one check of the FINAL file against the source
                    if not restored:  # skipped: just upscaled, so no `-U`
                        name = output_name(src, "upscale")
                        final = job_dir / name
                        if final.exists():
                            raise MediaError(f"output already exists, not overwriting: {name}", "output_conflict")
                else:
                    for op in OPS[operation]:
                        set_stage(op)
                        dst = stage / op / name
                        dst.parent.mkdir(parents=True)
                        if op == "restore":
                            if not self.restorer.restore(cur, dst, cfg.restore_timeout):
                                raise MediaError("restoration skipped without output; not continuing", "restore_skipped")
                        else:
                            self.upscaler.upscale(cur, dst, cfg.upscale_timeout)
                        set_stage(f"verify_{op}")
                        cur_info = validate_video(cfg, dst, cur_info, to_1080p=op == "upscale")
                        cur = dst  # the next stage consumes only the verified intermediate
            # Session closed (Qwen recovered) before the CPU-only web check and publication.
            set_stage("web_check")
            _, converted = convert_web(cfg, cur, stage / "web", lambda s: set_stage(f"web_{s}"))
            set_stage("publish")
            try:
                os.link(converted or cur, final)  # atomic, fails if `final` exists
            except FileExistsError:
                raise MediaError(f"output already exists, not overwriting: {name}", "output_conflict")
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        return final


def build_adapter(cfg: Config):
    if cfg.processing != "real":
        return FakeAdapter()
    if cfg.hppc is None:
        return RealProcessingAdapter(cfg)  # everything not_configured
    # each operation is ONE host run; `both` is a single broker job (wrapper video-both), never two wrappers.
    return RealProcessingAdapter(cfg, restorer=HppcRestorer(cfg.hppc), upscaler=HppcUpscaler(cfg.hppc),
                                 gpu=HostOwnedSession(), operations=frozenset({"restore", "upscale", "both"}),
                                 both=HppcBoth(cfg.hppc))
