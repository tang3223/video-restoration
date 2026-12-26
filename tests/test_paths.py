import pytest

from videosvc.paths import PathError, resolve_source


@pytest.fixture
def roots(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.mkv").write_bytes(b"x")
    (root / "d").mkdir()
    (root / "t.txt").write_text("x")
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"x")
    (root / "link.mp4").symlink_to(outside)
    (root / "dirlink").symlink_to(tmp_path)
    return {"r": root.resolve()}


def test_ok(roots):
    assert resolve_source(roots, "r", "ok.mkv") == roots["r"] / "ok.mkv"


@pytest.mark.parametrize("rel", ["", "/etc/passwd", "../outside.mp4", "d/../../outside.mp4",
                                 "link.mp4", "dirlink/outside.mp4", "d", "t.txt", "missing.mp4",
                                 "a\\b.mp4", "ok.mkv\x00.txt"])
def test_rejected(roots, rel):
    with pytest.raises(PathError):
        resolve_source(roots, "r", rel)


def test_unknown_root(roots):
    with pytest.raises(PathError):
        resolve_source(roots, "nope", "ok.mkv")
