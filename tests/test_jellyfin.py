import json
import urllib.error

import pytest
from fastapi.testclient import TestClient

from videosvc.api import create_app
from videosvc.config import Config
from videosvc.db import connect
from videosvc.jellyfin import JellyfinClient

KEY = "sekret-key-123"
MAP = [{"jf_prefix": "/volume1/video", "root_id": "r1", "prefix": "2024"}]


class Fake:
    """Injected fetch: records URLs, serves catalog pages and posters, or raises."""
    def __init__(self, items=(), error=None, raw=None, poster=(b"IMG", "image/jpeg; charset=x")):
        self.items, self.error, self.raw, self.poster, self.urls = list(items), error, raw, poster, []

    def __call__(self, url, timeout):
        self.urls.append(url)
        if self.error:
            raise self.error
        if "/Images/Primary" in url:
            return self.poster
        if self.raw is not None:
            return self.raw, "application/json"
        q = dict(p.split("=") for p in url.split("?")[1].split("&"))
        s, n = int(q["StartIndex"]), int(q["Limit"])
        return json.dumps({"Items": self.items[s:s + n], "TotalRecordCount": len(self.items)}).encode(), "application/json"


def item(path, id="abc123", name="Title", year=2024):
    return {"Id": id, "Name": name, "ProductionYear": year, "Path": path}


def client(fake, path_map=MAP, **kw):
    return JellyfinClient("http://jf:8096/", KEY, path_map, fetch=fake, **kw)


def test_mapping_boundaries_and_unmapped():
    f = Fake([item("/volume1/video/2024/sub/a.mp4"), item("/volume1/videoX/2024/sub/b.mp4", "zzz")])
    c = client(f)
    assert c.meta_for("r1", "sub/a.mp4") == {"title": "Title", "year": 2024, "poster_url": "/jellyfin/poster/abc123"}
    assert c.meta_for("r1", "sub/b.mp4") is None  # /volume1/videoX must not match /volume1/video
    assert c.meta_for("r1", "sub/A.mp4") is None  # case-sensitive unless configured
    assert c.meta_for("other", "sub/a.mp4") is None  # unmapped root
    assert c.meta_for("r1", "sub/missing.mp4") is None


def test_case_and_backslash_only_when_configured():
    f = Fake([item("D:\\Video\\2024\\Sub\\A.mp4")])
    win = [{"jf_prefix": "D:\\Video", "root_id": "r1", "prefix": "2024"}]
    assert client(f, win).meta_for("r1", "Sub/A.mp4")["title"] == "Title"  # backslash from the prefix style
    assert client(f, win).meta_for("r1", "sub/a.mp4") is None
    assert client(f, [{**win[0], "ignore_case": True}]).meta_for("r1", "sub/a.mp4")["title"] == "Title"


def test_cache_and_ttl():
    t = [0.0]
    f = Fake([item("/volume1/video/2024/a.mp4")])
    c = client(f, ttl=100, clock=lambda: t[0])
    c.meta_for("r1", "a.mp4"), c.meta_for("r1", "b.mp4")
    assert len(f.urls) == 1
    t[0] = 99
    c.meta_for("r1", "a.mp4")
    assert len(f.urls) == 1
    t[0] = 101
    c.meta_for("r1", "a.mp4")
    assert len(f.urls) == 2


def test_paging():
    f = Fake([item(f"/volume1/video/2024/{i}.mp4", id=f"i{i}") for i in range(1200)])
    c = client(f)
    assert c.meta_for("r1", "1199.mp4")["poster_url"].endswith("i1199")
    assert len(f.urls) == 3


@pytest.mark.parametrize("fake", [Fake(error=urllib.error.URLError("boom http://x?api_key=" + KEY)),
                                  Fake(error=urllib.error.HTTPError("http://x?api_key=" + KEY, 500, "e", {}, None)),
                                  Fake(raw=b"not json"), Fake(raw=b'{"nope": 1}')])
def test_upstream_failure_is_none_with_reason_and_backoff(fake):
    c = client(fake)
    assert c.meta_for("r1", "a.mp4") is None
    st = c.status()
    assert st["available"] is False and st["reason"] and KEY not in st["reason"]
    c.meta_for("r1", "b.mp4")
    assert len(fake.urls) == 1  # failure is not retried per item


def test_unconfigured_client():
    c = JellyfinClient()
    assert c.status() == {"available": False, "reason": "not configured"}
    assert c.meta_for("r1", "a") is None and c.fetch_poster("abc") is None


def test_poster_fetch_never_uses_client_url():
    f = Fake()
    assert client(f).fetch_poster("abc123") == (b"IMG", "image/jpeg")
    assert f.urls[0] == "http://jf:8096/Items/abc123/Images/Primary"
    assert client(Fake(poster=(b"<html>", "text/html"))).fetch_poster("abc") is None
    assert client(Fake(error=OSError("x"))).fetch_poster("abc") is None


def test_config_validation(tmp_path):
    root = tmp_path / "m"
    root.mkdir()
    root.chmod(0o555)

    def mk(**kw):
        return Config(database_url="postgresql://x", roots={"r1": root}, work_dir=tmp_path / "w", **kw)
    try:
        assert mk().jellyfin_url is None
        ok = dict(jellyfin_url="http://jf:8096", jellyfin_api_key=KEY, jellyfin_path_map=MAP)
        c = mk(**ok)
        assert c.jellyfin_timeout == 10 and KEY not in repr(c)
        for bad in (dict(ok, jellyfin_api_key=None), dict(ok, jellyfin_url="ftp://jf"),
                    dict(ok, jellyfin_url="http://u:p@jf"), dict(ok, jellyfin_path_map=[]),
                    dict(ok, jellyfin_path_map=[{"jf_prefix": "/a", "root_id": "nope"}]),
                    dict(ok, jellyfin_path_map=[{"jf_prefix": "/a"}]), dict(ok, jellyfin_timeout=0)):
            with pytest.raises(ValueError):
                mk(**bad)
    finally:
        root.chmod(0o755)


def test_config_from_env(monkeypatch, tmp_path):
    root = tmp_path / "m"
    root.mkdir()
    root.chmod(0o555)
    try:
        for k, v in {"VS_DATABASE_URL": "postgresql://x", "VS_ROOTS": json.dumps({"r1": str(root)}),
                     "VS_WORK_DIR": str(tmp_path / "w"), "VS_JELLYFIN_URL": "http://jf:8096",
                     "VS_JELLYFIN_API_KEY": KEY, "VS_JELLYFIN_PATH_MAP": json.dumps(MAP),
                     "VS_JELLYFIN_TIMEOUT": "3"}.items():
            monkeypatch.setenv(k, v)
        c = Config.from_env()
        assert c.jellyfin_timeout == 3 and c.jellyfin_path_map[0]["prefix"] == "2024"
        monkeypatch.setenv("VS_JELLYFIN_PATH_MAP", "{bad")
        with pytest.raises(ValueError):
            Config.from_env()
    finally:
        root.chmod(0o755)


# ---- HTTP (need the disposable PostgreSQL via the cfg fixture) ----

def make_scan(cfg, rel="sub/a.mp4"):
    with connect(cfg.database_url) as c:
        sid = c.execute("INSERT INTO scans (root_id, rel_path, status) VALUES ('r1','','completed') RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO scan_items (scan_id, rel_path, status) VALUES (%s,%s,'done')", (sid, rel))
    return sid


def test_unconfigured_http(cfg):
    with TestClient(create_app(cfg, run_worker=False)) as c:
        sid = make_scan(cfg)
        assert c.get("/capabilities").json()["jellyfin"] == {"available": False, "reason": "not configured"}
        assert [i["jellyfin"] for i in c.get(f"/scans/{sid}").json()["items"]] == [None]
        assert c.get("/jellyfin/poster/abc123").status_code == 404


def test_configured_http(cfg):
    f = Fake([item("/volume1/video/2024/sub/a.mp4")])
    with TestClient(create_app(cfg, run_worker=False, jellyfin=client(f))) as c:
        sid = make_scan(cfg)
        assert c.get("/capabilities").json()["jellyfin"] == {"available": True, "reason": None}
        body = c.get(f"/scans/{sid}").json()
        assert body["items"][0]["jellyfin"] == {"title": "Title", "year": 2024, "poster_url": "/jellyfin/poster/abc123"}
        r = c.get("/jellyfin/poster/abc123")
        assert (r.status_code, r.content, r.headers["content-type"]) == (200, b"IMG", "image/jpeg")
        assert r.headers["cache-control"] == "public, max-age=86400"
        for bad in ("a.b", "a%2Fb", "x" * 65, "%20"):
            assert c.get(f"/jellyfin/poster/{bad}").status_code in (404, 422)
        assert c.get("/jellyfin/poster/" + "x" * 65).status_code == 422
        assert KEY not in c.get("/capabilities").text + c.get(f"/scans/{sid}").text


def test_upstream_down_http(cfg):
    c_ = client(Fake(error=urllib.error.URLError("down " + KEY)))
    with TestClient(create_app(cfg, run_worker=False, jellyfin=c_)) as c:
        sid = make_scan(cfg)
        r = c.get(f"/scans/{sid}")
        assert r.status_code == 200 and r.json()["items"][0]["jellyfin"] is None
        caps = c.get("/capabilities").json()["jellyfin"]
        assert caps["available"] is False and KEY not in json.dumps(caps)
        r = c.get("/jellyfin/poster/abc123")
        assert r.status_code == 502 and KEY not in r.text


def test_auth_header_not_query_param(monkeypatch):
    """Jellyfin 12.4 rejects ?api_key= (401); the token must travel in the Emby header."""
    import videosvc.jellyfin as jf
    seen = {}

    def fake(url, timeout, headers=None):
        seen["url"], seen["headers"] = url, headers or {}
        return b'{"Items": [], "TotalRecordCount": 0}', "application/json"

    monkeypatch.setattr(jf, "_http_get", fake)
    c = jf.JellyfinClient("http://jf:8096", KEY, [{"jf_prefix": "/v", "root_id": "r"}])
    c.meta_for("r", "a.mp4")
    assert "api_key" not in seen["url"] and KEY not in seen["url"]
    assert seen["headers"]["Authorization"] == f'MediaBrowser Token="{KEY}"'
