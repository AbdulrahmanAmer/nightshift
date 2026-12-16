import sqlite3
from pathlib import Path

from ns_common.db import Db


def _columns(db: Db, table: str) -> set[str]:
    return {r["name"] for r in db.query(f"pragma table_info({table})")}


def test_new_columns_and_assistant_table(tmp_path: Path):
    with Db(tmp_path / "s.db") as db:
        db.migrate()
        assert {"rights_confirmed", "title"} <= _columns(db, "sources")
        assert {"status", "title", "source"} <= _columns(db, "ideas")
        assert {"id", "ts", "role", "content", "tool_calls_json"} == _columns(db, "assistant_messages")
        db.execute("insert into sources(source_id, path, imported_at) values ('s','p','2026-11-01')")
        row = db.one("select rights_confirmed, title from sources where source_id='s'")
        assert row is not None and row["rights_confirmed"] == 0 and row["title"] is None
        db.execute("insert into channels(slug, display_name, created_at) values ('a','A','2026-11-01')")
        db.execute("insert into ideas(channel, premise, twist, created_at) values ('a','p','t','2026-11-01')")
        idea = db.one("select status, source from ideas")
        assert idea is not None and idea["status"] == "new" and idea["source"] is None


def test_migrate_upgrades_a_database_made_by_the_old_schema(tmp_path: Path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "create table sources(source_id text primary key, channel text, path text not null,"
        " duration_s real, sha256 text, imported_at text not null, template text,"
        " status text not null default 'imported');"
        "create table ideas(idea_id integer primary key autoincrement, channel text not null,"
        " job_id text, premise text not null, twist text not null, embedding blob,"
        " created_at text not null, used integer not null default 0);"
    )
    conn.close()
    with Db(path) as db:
        db.migrate()
        db.migrate()
        assert {"rights_confirmed", "title"} <= _columns(db, "sources")
        assert {"status", "title", "source"} <= _columns(db, "ideas")


IDEA_STORY_COLUMNS = {"setting", "protagonist", "keywords", "why_chapters", "updated_at"}


def test_idea_bank_keeps_the_fields_the_story_needs(tmp_path: Path):
    """08b-01: a fresh database has them from schema.sql."""
    with Db(tmp_path / "s.db") as db:
        db.migrate()
        assert IDEA_STORY_COLUMNS <= _columns(db, "ideas")


def test_migrate_adds_the_idea_story_columns_to_an_older_database(tmp_path: Path):
    """08b-01: a bank made before these columns keeps its rows and gains the columns."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "create table channels(slug text primary key, display_name text not null, created_at text not null,"
        " status text not null default 'active');"
        "insert into channels values ('a','A','2026-11-01','active');"
        "create table ideas(idea_id integer primary key autoincrement, channel text not null,"
        " job_id text, premise text not null, twist text not null, embedding blob,"
        " created_at text not null, used integer not null default 0,"
        " status text not null default 'new', title text, source text);"
        "insert into ideas(channel, premise, twist, created_at, status)"
        " values ('a','old premise','old twist','2026-11-01','approved');"
    )
    conn.close()
    with Db(path) as db:
        db.migrate()
        db.migrate()
        assert IDEA_STORY_COLUMNS <= _columns(db, "ideas")
        old = db.one("select premise, setting, keywords from ideas")
        assert old is not None and old["premise"] == "old premise" and old["setting"] is None


def test_clips_table_of_an_old_database_keeps_its_rows_and_gains_the_content_columns(tmp_path: Path):
    """08b-05: the clip cache stores what the site said about a clip (title, tags, size), the vector of that
    text and when the file was last used, next to the search words that fetched it."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "create table clips(source text not null, clip_id text not null, url text not null,"
        " license text not null, width integer, height integer, duration real, local_path text,"
        " fetched_at text not null, keywords text, primary key (source, clip_id));"
        "insert into clips values ('pixabay','7','https://p/7','Pixabay Content License',1080,1920,12.5,"
        " 'C:/cache/7.mp4','2026-11-01T10:00:00+00:00','[\"rain\"]');"
    )
    conn.close()
    with Db(path) as db:
        db.migrate()
        db.migrate()
        assert {"title", "tags", "size_bytes", "embedding", "last_used_at"} <= _columns(db, "clips")
        row = db.one("select * from clips where clip_id='7'")
        assert row is not None and row["keywords"] == '["rain"]' and row["local_path"] == "C:/cache/7.mp4"
        assert row["duration"] == 12.5 and row["title"] is None and row["embedding"] is None
    with Db(tmp_path / "new.db") as fresh:
        fresh.migrate()
        assert {"title", "tags", "size_bytes", "embedding", "last_used_at"} <= _columns(fresh, "clips")
