"""Read-only Jellyfin enrichment (stdlib only). Failure is never fatal: every error becomes None + a recorded reason."""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PAGE = 500
MAX_JSON = 256 * 1024 * 1024  # shortcut: whole catalog held in memory; revisit for libraries beyond ~1M items
MAX_POSTER = 10 * 1024 * 1024
FAIL_RETRY = 30  # seconds before retrying after a failed catalog build (stops a per-item timeout storm)


def parse_path_map(raw) -> list[dict]:
    """Validate VS_JELLYFIN_PATH_MAP (already json-decoded). Raises ValueError."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("VS_JELLYFIN_PATH_MAP must be a non-empty JSON array")
    out = []
    for e in raw:
        if (not isinstance(e, dict) or not set(e) <= {"jf_prefix", "root_id", "prefix", "ignore_case"}
                or not all(isinstance(e.get(k), str) and e[k] for k in ("jf_prefix", "root_id"))
                or not isinstance(e.get("prefix", ""), str) or not isinstance(e.get("ignore_case", False), bool)):
            raise ValueError("VS_JELLYFIN_PATH_MAP entries need string jf_prefix and root_id, optional string prefix "
                             "and boolean ignore_case")
        out.append({"jf_prefix": e["jf_prefix"], "root_id": e["root_id"], "prefix": e.get("prefix", "").strip("/"),
                    "ignore_case": e.get("ignore_case", False)})
    return out


def _http_get(url: str, timeout: float, headers: dict | None = None) -> tuple[bytes, str]:
    # Jellyfin 12.4 rejects ?api_key= (401); the Emby-style Token header is the only accepted form,
    # and it keeps the secret out of the URL and out of any error message.
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (scheme validated in Config)
        body = r.read(MAX_JSON + 1)
        if len(body) > MAX_JSON:
            raise ValueError("response too large")
        return body, r.headers.get("Content-Type", "")


def _norm(p: str) -> str:
    return p.replace("\\", "/").lower()


class JellyfinClient:
    def __init__(self, url=None, api_key=None, path_map=None, timeout=10.0, ttl=600.0, fetch=None, clock=time.monotonic):
        self._base = url.rstrip("/") if url else None
        self._key = api_key
        self._map = parse_path_map(path_map) if path_map else []
        self._timeout, self._ttl, self._clock = timeout, ttl, clock
        self._injected = fetch is not None
        self._fetch = fetch or _http_get
        self._lock = threading.Lock()
        self._exact: dict = {}
        self._folded: dict = {}
        self._expires = None  # None = never built
        self._error = None

    @classmethod
    def from_config(cls, cfg, **kw):
        return cls(cfg.jellyfin_url, cfg.jellyfin_api_key, cfg.jellyfin_path_map, cfg.jellyfin_timeout, **kw)

    @property
    def configured(self) -> bool:
        return bool(self._base and self._key and self._map)

    def status(self) -> dict:
        # No network here: reflects the last catalog build; before the first lookup it cannot know.
        if not self.configured:
            return {"available": False, "reason": "not configured"}
        return {"available": self._error is None, "reason": self._error}

    def _get(self, path: str, query: dict):
        url = f"{self._base}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        if self._injected:  # tests inject a 2-arg fake; the real transport carries the auth header
            return self._fetch(url, self._timeout)
        return _http_get(url, self._timeout, {"Authorization": f'MediaBrowser Token="{self._key}"'})

    def _fail(self, e: Exception) -> str:
        # Never echo str(e): it can carry the URL and request details.
        return f"{type(e).__name__} {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__

    def _build(self):
        exact, folded, start = {}, {}, 0
        while True:
            body, _ = self._get("/Items", {"IncludeItemTypes": "Movie", "Recursive": "true",
                                           "Fields": "Path,ProductionYear", "StartIndex": start, "Limit": PAGE})
            data = json.loads(body)
            items = data["Items"]
            for it in items:
                if isinstance(it.get("Path"), str) and it.get("Id"):
                    v = (it["Id"], it.get("Name"), it.get("ProductionYear"))
                    exact[it["Path"]] = v
                    folded[_norm(it["Path"])] = v
            start += len(items)
            if not items or start >= data.get("TotalRecordCount", 0):
                return exact, folded

    def _catalog(self):
        with self._lock:
            now = self._clock()
            if self._expires is None or now >= self._expires:
                try:
                    self._exact, self._folded = self._build()
                    self._error, self._expires = None, now + self._ttl
                except Exception as e:  # any failure: keep serving the stale catalog, retry soon
                    self._error, self._expires = self._fail(e), now + min(self._ttl, FAIL_RETRY)
            return self._exact, self._folded

    def meta_for(self, root_id: str, rel_path: str):
        if not self.configured:
            return None
        exact, folded = self._catalog()
        for m in self._map:
            if m["root_id"] != root_id:
                continue
            jf = m["jf_prefix"].rstrip("/\\")
            sep = "\\" if "\\" in jf and "/" not in jf else "/"
            full = sep.join([jf, *([m["prefix"]] if m["prefix"] else []), rel_path.replace("/", sep)])
            hit = folded.get(_norm(full)) if m["ignore_case"] else exact.get(full)
            if hit:
                return {"title": hit[1], "year": hit[2], "poster_url": f"/jellyfin/poster/{hit[0]}"}
        return None  # unmapped or unknown: never guess

    def fetch_poster(self, item_id: str):
        if not self.configured:
            return None
        try:
            body, ctype = self._get(f"/Items/{urllib.parse.quote(item_id, safe='')}/Images/Primary", {})
        except Exception as e:
            self._error = self._fail(e)  # surfaced via status(); the next catalog build clears it
            return None
        ctype = ctype.split(";")[0].strip().lower()
        return (body, ctype) if body and len(body) <= MAX_POSTER and ctype.startswith("image/") else None
