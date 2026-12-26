import pytest

from videosvc.config import Config


def mk(tmp_path, root):
    return Config(database_url="postgresql://x", roots={"r": root}, work_dir=tmp_path / "work")


def test_writable_root_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()  # default mode: writable by this user
    with pytest.raises(ValueError, match="writable"):
        mk(tmp_path, root)


def test_missing_or_file_root_rejected(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    for bad in (tmp_path / "nope", f):
        with pytest.raises(ValueError, match="existing directory"):
            mk(tmp_path, bad)


def test_readonly_root_accepted_and_untouched(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.mp4").write_bytes(b"src")
    root.chmod(0o555)
    try:
        before = sorted((p.name, p.stat().st_mtime_ns) for p in root.iterdir())
        assert mk(tmp_path, root).roots["r"] == root
        assert before == sorted((p.name, p.stat().st_mtime_ns) for p in root.iterdir())
        assert (root / "a.mp4").read_bytes() == b"src"
    finally:
        root.chmod(0o755)
