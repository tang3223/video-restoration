import json
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from pathlib import Path

from .hppc import HppcConfig
from .jellyfin import parse_path_map


def _flag(env, name: str) -> bool:
    v = env.get(name, "false").strip().lower()
    if v not in ("true", "false"):  # strict: a typo must not silently mean "off" or "on"
        raise ValueError(f"{name} must be 'true' or 'false', got {v!r}")
    return v == "true"


@dataclass(frozen=True)
class Config:
    database_url: str
    roots: dict[str, Path]  # root id -> directory; source immutability REQUIRES a genuinely read-only mount
    work_dir: Path  # per-job outputs; must be outside every root
    host: str = "127.0.0.1"
    port: int = 8080
    poll_seconds: float = 0.5
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    probe_timeout: float = 30
    convert_timeout: float = 3600
    scan_max_files: int = 2000  # inventory limits; exceeding any fails the scan instead of truncating silently
    scan_max_entries: int = 50000
    scan_max_depth: int = 12
    frame_timeout: float = 60  # per extracted frame
    kukkiri_enabled: bool = False  # VS_KUKKIRI_ENABLED; explicit opt-in
    # VS_GPU_SESSION_ACTIVE: deployment assertion that the host wrapper holds the shared GPU lock and Qwen is stopped.
    # An env var is NOT proof of that; the host wrapper must enforce it. The app never controls the GPU or services.
    gpu_session_active: bool = False
    kukkiri_imports: dict[str, str] | None = None  # VS_KUKKIRI_IMPORTS: symbol -> module, see README
    # VS_PROCESSING: "fake" (default) or "real". Real only selects RealProcessingAdapter, whose production backends and
    # GPU session are not configured yet, so jobs fail visibly. VS_GPU_SESSION_ACTIVE is never consulted for processing.
    processing: str = "fake"
    restore_timeout: float = 7200  # per backend call
    upscale_timeout: float = 7200
    # VS_HPPC JSON {socket,staging} (host broker unix socket, staging bind-mounted at the same path); None = fail closed (not_configured). Enables upscale and restore only.
    hppc: HppcConfig | None = None
    # VS_PUBLISH_ROOTS JSON {root_id: dir}: separate scoped write view of the same share, per source root id. Empty
    # (default) = no NAS publication; outputs stay in work_dir. Only the publisher ever writes here.
    publish_roots: dict[str, Path] | None = None
    # VS_PUBLISH_REQUIRED: a job that produces a real deliverable for a root id with no publish view FAILS
    # (`publish_not_configured`) instead of succeeding with the output left only in work_dir.
    publish_required: bool = False
    # VS_JELLYFIN_URL / VS_JELLYFIN_API_KEY / VS_JELLYFIN_PATH_MAP: optional read-only enrichment; all three or none.
    # The key is a secret: never in repr, logs or responses. Unset = feature disabled.
    jellyfin_url: str | None = None
    jellyfin_api_key: str | None = field(default=None, repr=False)
    jellyfin_path_map: list[dict] | None = None
    jellyfin_timeout: float = 10

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ
        return cls(
            database_url=e["VS_DATABASE_URL"],  # e.g. postgresql://user:pw@127.0.0.1/videosvc
            roots={k: Path(v).resolve() for k, v in json.loads(e["VS_ROOTS"]).items()},
            work_dir=Path(e["VS_WORK_DIR"]).resolve(),
            host=e.get("VS_HOST", "127.0.0.1"),
            port=int(e.get("VS_PORT", "8080")),
            ffmpeg=e.get("VS_FFMPEG", "ffmpeg"),
            ffprobe=e.get("VS_FFPROBE", "ffprobe"),
            probe_timeout=float(e.get("VS_PROBE_TIMEOUT", "30")),
            convert_timeout=float(e.get("VS_CONVERT_TIMEOUT", "3600")),
            scan_max_files=int(e.get("VS_SCAN_MAX_FILES", "2000")),
            scan_max_entries=int(e.get("VS_SCAN_MAX_ENTRIES", "50000")),
            scan_max_depth=int(e.get("VS_SCAN_MAX_DEPTH", "12")),
            frame_timeout=float(e.get("VS_FRAME_TIMEOUT", "60")),
            kukkiri_enabled=_flag(e, "VS_KUKKIRI_ENABLED"),
            gpu_session_active=_flag(e, "VS_GPU_SESSION_ACTIVE"),
            kukkiri_imports=json.loads(e["VS_KUKKIRI_IMPORTS"]) if e.get("VS_KUKKIRI_IMPORTS") else None,
            processing=e.get("VS_PROCESSING", "fake").strip().lower(),
            restore_timeout=float(e.get("VS_RESTORE_TIMEOUT", "7200")),
            upscale_timeout=float(e.get("VS_UPSCALE_TIMEOUT", "7200")),
            hppc=HppcConfig.from_json(e["VS_HPPC"]) if e.get("VS_HPPC") else None,
            publish_roots={k: Path(v).resolve() for k, v in json.loads(e["VS_PUBLISH_ROOTS"]).items()}
            if e.get("VS_PUBLISH_ROOTS") else None,
            publish_required=_flag(e, "VS_PUBLISH_REQUIRED"),
            jellyfin_url=e.get("VS_JELLYFIN_URL") or None,
            jellyfin_api_key=e.get("VS_JELLYFIN_API_KEY") or None,
            jellyfin_path_map=json.loads(e["VS_JELLYFIN_PATH_MAP"]) if e.get("VS_JELLYFIN_PATH_MAP") else None,
            jellyfin_timeout=float(e.get("VS_JELLYFIN_TIMEOUT", "10")),
        )

    def __post_init__(self):
        if self.processing not in ("fake", "real"):  # strict: a typo must not silently pick a mode
            raise ValueError(f"VS_PROCESSING must be 'fake' or 'real', got {self.processing!r}")
        jf = (self.jellyfin_url, self.jellyfin_api_key, self.jellyfin_path_map)
        if any(jf):
            if not all(jf):
                raise ValueError("VS_JELLYFIN_URL, VS_JELLYFIN_API_KEY and VS_JELLYFIN_PATH_MAP must be set together")
            u = urlsplit(self.jellyfin_url)
            if u.scheme not in ("http", "https") or not u.hostname or u.username or u.query or u.fragment:
                raise ValueError("VS_JELLYFIN_URL must be an http(s) URL without credentials or query")
            object.__setattr__(self, "jellyfin_path_map", parse_path_map(self.jellyfin_path_map))
            for m in self.jellyfin_path_map:
                if m["root_id"] not in self.roots:
                    raise ValueError(f"VS_JELLYFIN_PATH_MAP root_id {m['root_id']!r} is not a configured root")
        if not self.jellyfin_timeout > 0:
            raise ValueError("VS_JELLYFIN_TIMEOUT must be > 0")
        if self.kukkiri_enabled:
            if not self.gpu_session_active:
                raise ValueError("VS_KUKKIRI_ENABLED=true requires VS_GPU_SESSION_ACTIVE=true "
                                 "(host must hold the GPU lock with Qwen stopped)")
            names = ("gate", "CensorDetector", "RFDETRSize", "detector_checkpoint", "detector_size", "default_dir",
                     "pick")
            imp = self.kukkiri_imports
            if not isinstance(imp, dict) or any(not isinstance(imp.get(n), str) or not imp[n] for n in names):
                raise ValueError(f"VS_KUKKIRI_IMPORTS must be a JSON object mapping each of {names} to a module")
        for k, p in (self.publish_roots or {}).items():
            r = self.roots.get(k)
            if r is None or not p.is_dir():
                raise ValueError(f"VS_PUBLISH_ROOTS key {k!r} needs a known root id and an existing directory")
            # The publish view is either the read root itself (one approved rw mount; the application then protects
            # originals: no-clobber publish, check_not_source) or a separate path. Partial overlaps and work_dir are refused.
            if p != r and (p.is_relative_to(r) or r.is_relative_to(p)) or \
                    p == self.work_dir or p.is_relative_to(self.work_dir) or self.work_dir.is_relative_to(p):
                raise ValueError(f"publish root for {k!r} must equal its read root or be disjoint from it and work_dir")
        shared = {self.roots[k] for k, p in (self.publish_roots or {}).items() if p == self.roots[k]}
        for r in self.roots.values():
            if not r.is_dir():
                raise ValueError(f"media root is not an existing directory: {r}")
            # Guardrail only, NOT the immutability guarantee. os.access reflects mode bits and EROFS; it is True
            # for uid 0 / CAP_DAC_OVERRIDE on a rw mount, so such a root is rejected on purpose, except a root that is
            # also its own publish root (user-approved rw mount; originals protected by the publisher, not the mount).
            # shortcut: checks the root dir only, not files inside it or other writers.
            if r not in shared and os.access(r, os.W_OK):
                raise ValueError(f"media root is writable by the service (mount/permission it read-only): {r}")
            if self.work_dir == r or self.work_dir.is_relative_to(r) or r.is_relative_to(self.work_dir):
                raise ValueError("work_dir and media roots must not overlap")
