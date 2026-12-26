"""Media/hardware adapter boundary. Only the worker calls this; the API never does.

FakeAdapter touches no GPU and never writes to the source; real adapters come in later phases.
"""
from pathlib import Path
from typing import Callable


def output_name(src: Path, operation: str) -> str:
    # `-U` marks successful restoration only (restore, both); upscale-only keeps the stem.
    suffix = "-U" if operation in ("restore", "both") else ""
    return f"{src.stem}{suffix}.mp4"


class FakeAdapter:
    def run(self, src: Path, operation: str, job_dir: Path, set_stage: Callable[[str], None]) -> Path:
        stages = {"restore": ["restore"], "upscale": ["upscale"], "both": ["restore", "upscale"]}[operation]
        for stage in stages:
            set_stage(stage)
            if "fail" in src.name:  # test hook: simulated failure
                raise RuntimeError(f"fake {stage} failed")
        set_stage("publish")
        job_dir.mkdir(parents=True, exist_ok=True)
        out = job_dir / output_name(src, operation)
        with open(out, "x") as f:  # 'x': never overwrite
            f.write(f"fake output of {operation}\n")
        return out
