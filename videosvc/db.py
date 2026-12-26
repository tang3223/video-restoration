from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = Path(__file__).parent / "migrations"


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, row_factory=dict_row, autocommit=True)


def migrate(url: str) -> None:
    """Apply unapplied migrations/*.sql in name order, each in one transaction, serialized by an advisory lock."""
    with connect(url) as c:
        c.execute("SELECT pg_advisory_lock(7461001)")
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
        done = {r["name"] for r in c.execute("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            with c.transaction():
                c.execute(f.read_text())
                c.execute("INSERT INTO schema_migrations VALUES (%s)", (f.name,))
        c.execute("SELECT pg_advisory_unlock(7461001)")


def mark_interrupted(url: str) -> int:
    """At startup, anything still 'running' (or SIGSTOPped 'paused') died with the previous process. Never re-queued."""
    with connect(url) as c:
        c.execute("UPDATE scans SET status='interrupted', error='service stopped while scan was running',"
                  " updated_at=now() WHERE status='running'")
        return c.execute(
            "UPDATE jobs SET status='interrupted', error='service stopped while job was running',"
            " updated_at=now() WHERE status IN ('running','paused')"
        ).rowcount
