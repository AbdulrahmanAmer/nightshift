import re
from datetime import date
from pathlib import Path

from ns_common.db import Db, new_job_id


def test_migrate_creates_tables(tmp_path: Path):
    with Db(tmp_path / "studio.db") as db:
        db.migrate()
        names = {r["name"] for r in db.query("select name from sqlite_master where type='table'")}
    assert {"channels", "ideas", "stories", "parts", "clips", "clip_usage", "combos", "outputs", "runs",
            "uploads", "analytics", "pool_weights", "calibration", "incidents", "sources",
            "dashboard_jobs", "assistant_messages", "conversations", "messages", "actions",
            "queued_messages"} <= names


def test_migrate_is_idempotent(tmp_path: Path):
    db = Db(tmp_path / "s.db")
    db.migrate()
    db.migrate()
    db.close()


def test_insert_and_query(tmp_path: Path):
    with Db(tmp_path / "s.db") as db:
        db.migrate()
        db.execute(
            "insert into channels(slug, display_name, created_at) values (?,?,?)", ("a", "A", "2026-11-01")
        )
        row = db.one("select display_name from channels where slug=?", ("a",))
        assert row is not None
        assert row["display_name"] == "A"


def test_backup_rotates(tmp_path: Path):
    db = Db(tmp_path / "s.db")
    db.migrate()
    bdir = tmp_path / "backup"
    for d in range(1, 17):
        db.backup(bdir, keep=14, today=date(2026, 11, d))
    files = sorted(p.name for p in bdir.glob("studio-*.db"))
    assert len(files) == 14 and files[0] == "studio-20261103.db"
    db.close()


def test_new_job_id_format():
    jid = new_job_id("after-dark")
    assert re.fullmatch(r"after-dark-\d{8}-[0-9a-f]{4}", jid)


def test_executemany_is_all_or_nothing(tmp_path: Path):
    """08b-15: the connection is in autocommit (`isolation_level=None`), so `with conn:` began nothing and
    each row was committed alone: a bad third row left the first two behind."""
    import sqlite3

    import pytest

    with Db(tmp_path / "s.db") as db:
        db.execute("create table t(id integer primary key)")
        with pytest.raises(sqlite3.IntegrityError):
            db.executemany("insert into t(id) values (?)", [(1,), (2,), (1,)])
        assert db.query("select id from t") == []
        db.executemany("insert into t(id) values (?)", [(1,), (2,)])
        assert [r["id"] for r in db.query("select id from t order by id")] == [1, 2]


def test_migrate_survives_another_process_adding_the_column_first(tmp_path: Path):
    """08b-15: two processes migrate the same file; the second one's check said the column was missing and its
    ALTER then met the column the first had just added ("duplicate column name")."""
    import sqlite3

    from ns_common import db as db_module

    path = tmp_path / "s.db"
    with Db(path) as first:
        first.migrate()

    class Stale(Db):
        """Its column check was made before the other process's ALTER: it sees no added column."""

        def connect(self) -> sqlite3.Connection:
            conn = super().connect()
            real = conn

            class Proxy:
                def execute(self, sql: str, *a: object) -> object:
                    if sql.upper().startswith("PRAGMA TABLE_INFO"):
                        return iter(())
                    return real.execute(sql, *a)

                def executescript(self, sql: str) -> object:
                    return real.executescript(sql)

            return Proxy()  # type: ignore[return-value]

    stale = Stale(path)
    try:
        stale.migrate()  # raised sqlite3.OperationalError: duplicate column name: rights_confirmed
    finally:
        stale.close()
    assert db_module._ADDED_COLUMNS  # the table it tried to alter is the shipped one
    with Db(path) as again:
        names = {r["name"] for r in again.query("pragma table_info(sources)")}
    assert {"rights_confirmed", "title"} <= names
