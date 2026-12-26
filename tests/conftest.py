import os
import uuid

import psycopg
import pytest

from videosvc.config import Config

ADMIN_URL = os.environ.get("VS_TEST_DATABASE_URL")  # separately provisioned PostgreSQL; never SQLite


@pytest.fixture
def cfg(tmp_path):
    if not ADMIN_URL:
        pytest.skip("set VS_TEST_DATABASE_URL to a disposable PostgreSQL URL")
    schema = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in ADMIN_URL else "?"
    url = f"{ADMIN_URL}{sep}options=-csearch_path%3D{schema}"
    media = tmp_path / "media"
    (media / "sub").mkdir(parents=True)
    (media / "sub" / "a.mp4").write_bytes(b"src")
    (media / "fail.mp4").write_bytes(b"src")
    (media / "notes.txt").write_text("x")
    media.chmod(0o555)  # roots must be read-only to the service
    yield Config(database_url=url, roots={"r1": media.resolve()}, work_dir=(tmp_path / "work").resolve(),
                 poll_seconds=0.05)
    media.chmod(0o755)  # let tmp_path cleanup work
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f"DROP SCHEMA {schema} CASCADE")
