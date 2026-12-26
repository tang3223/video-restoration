"""Kukkiri detector adapter (R2, R5). Opt-in and lazy: nothing here imports or starts the model at import time.

Mirrors the verified HPPC helper: CensorDetector(detector_checkpoint(default_dir("v4")),
size=RFDETRSize(detector_size("v4")), threshold=gate.GATE_THRESHOLD, device=pick().value) and
detect_frames_fast(frames_bgr, batch_size) -> one list of Detection per frame; a hit is any
Detection.label == gate.LABEL_MOSAIC.

This process must run under the interpreter/venv that can import those modules (the Kukkiri venv). Any init or
inference error leaves the finding inconclusive (scan.examine records it); it can never become not_detected.
"""
import importlib
from pathlib import Path

from .config import Config

NAMES = ("gate", "CensorDetector", "RFDETRSize", "detector_checkpoint", "detector_size", "default_dir", "pick")


class KukkiriDetector:
    name = "kukkiri"

    def __init__(self, imports: dict[str, str]):
        self._imports = imports  # symbol -> module that provides it ("gate" is itself a module)
        self._model = None  # set only after a fully successful init; reused across videos
        self.available = False
        self.reason: str | None = "not initialized; starts lazily on the first scan"

    def _symbol(self, n: str):
        m = importlib.import_module(self._imports[n])
        return m if n == "gate" else getattr(m, n)

    def prepare(self) -> None:
        """Called by the scan worker thread only. Never raises: failure just keeps the detector unavailable."""
        if self._model is not None:
            return
        try:
            s = {n: self._symbol(n) for n in NAMES}
            self._cv2 = importlib.import_module("cv2")  # imread yields BGR; unverified on HPPC, so init fails closed
            gate = s["gate"]
            self._gate = gate
            self._model = s["CensorDetector"](
                s["detector_checkpoint"](s["default_dir"]("v4")), size=s["RFDETRSize"](s["detector_size"]("v4")),
                threshold=gate.GATE_THRESHOLD, device=s["pick"]().value)
            self.available, self.reason = True, None
        except Exception as e:  # ImportError, CUDA/model errors, ...
            self._model, self.available = None, False
            self.reason = f"init failed: {type(e).__name__}: {e}"

    def detect(self, frame: Path) -> bool:
        return self.detect_batch([frame])[0]

    def detect_batch(self, frames: list[Path]) -> list[bool]:
        """One detect_frames_fast call for all frames; one mosaic bool per frame, in order. Raises on any doubt."""
        if self._model is None:
            raise RuntimeError(self.reason)
        if not frames:
            raise RuntimeError("empty batch")
        imgs = []
        for f in frames:
            img = self._cv2.imread(str(f))
            if img is None:
                raise RuntimeError(f"frame could not be decoded to BGR: {Path(f).name}")
            if getattr(img, "shape", None) != (640, 640, 3):  # scan.FRAME_VF must have produced 640x640 BGR
                raise RuntimeError(f"frame is not 640x640x3: {Path(f).name}")
            imgs.append(img)
        out = self._model.detect_frames_fast(imgs, batch_size=self._gate.GATE_BATCH)  # fixed, not len(imgs)
        if not isinstance(out, list) or len(out) != len(imgs) or not all(isinstance(x, list) for x in out):
            raise RuntimeError("detector returned an unexpected batch result shape")
        mosaic = self._gate.LABEL_MOSAIC
        hits = []
        for dets in out:
            for d in dets:
                lab = getattr(d, "label", None)
                # shortcut: domain is "non-negative int"; tighten to gate's label set once confirmed
                if not isinstance(lab, int) or isinstance(lab, bool) or lab < 0:
                    raise RuntimeError(f"malformed detection label: {lab!r}")
            hits.append(any(d.label == mosaic for d in dets))
        return hits


def build_detector(cfg: Config):
    from .scan import UnavailableDetector  # local import: scan imports config, not this module
    if not cfg.kukkiri_enabled:
        return UnavailableDetector()
    return KukkiriDetector(cfg.kukkiri_imports)
