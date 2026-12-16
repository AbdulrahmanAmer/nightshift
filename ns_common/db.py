from __future__ import annotations

import contextlib
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ns_common.errors import NsError
from ns_common.paths import contracts_dir

if TYPE_CHECKING:
    from ns_common.logging import NsLogger
    from ns_common.paths import Paths

# How often `claim_job_id` draws again before it gives up. An id has 65536 values per name and day, so 64
# refusals in a row mean the claim itself is broken (a folder that cannot be made), not bad luck.
JOB_ID_TRIES = 64


def new_job_id(slug: str, when: datetime | None = None) -> str:
    """A candidate id `<slug>-<yyyymmdd>-<4 hex>`. It is NOT known to be free: 16 random bits per name and
    day repeat (20 ids a day collide about once in 300 days). Whoever makes something under the id takes it
    with `claim_job_id`, which draws again when the id already names something."""
    when = when or datetime.now(UTC)
    return f"{slug}-{when:%Y%m%d}-{secrets.token_hex(2)}"


def claim_job_id(slug: str, claim: Callable[[str], object], when: datetime | None = None) -> str:
    """Draw ids until `claim(job_id)` takes one, and return it.

    `claim` makes the thing the id names in ONE step that fails when it is already there, and reports that
    with `FileExistsError` (a folder: `claim_dir`) or `sqlite3.IntegrityError` (a row with a unique key).
    Asking first and making it afterwards is not a claim: two processes (the dashboard and the nightly run)
    can both be told the id is free. Every other error of `claim` goes to the caller unchanged.
    `NS-E205` after `JOB_ID_TRIES` refusals in a row."""
    last = ""
    for _ in range(JOB_ID_TRIES):
        job_id = new_job_id(slug, when)
        try:
            claim(job_id)
        except (FileExistsError, sqlite3.IntegrityError) as e:
            last = f"{job_id}: {e}"
            continue
        return job_id
    raise NsError("NS-E205", f"{JOB_ID_TRIES} ids in a row for {slug!r} were taken; the last was {last}")


def claim_dir(path_for: Callable[[str], Path]) -> Callable[[str], None]:
    """A `claim` for `claim_job_id`: make the folder `path_for(job_id)`, failing when it exists.

    Creating a folder is one step for the file system, so of two makers of the same id exactly one gets it.
    Missing parent folders are made."""

    def claim(job_id: str) -> None:
        path_for(job_id).mkdir(parents=True, exist_ok=False)

    return claim


# Columns added to existing tables after the first release (CR-C8-3, idea bank). `CREATE TABLE IF NOT EXISTS`
# does not alter a database made by an older schema.sql, so `migrate()` adds what is missing.
_ADDED_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "sources": (("rights_confirmed", "INTEGER NOT NULL DEFAULT 0"), ("title", "TEXT")),
    "ideas": (
        ("status", "TEXT NOT NULL DEFAULT 'new'"),
        ("title", "TEXT"),
        ("source", "TEXT"),
        # 08b-01: the fields the story needs (`Idea`); NULL in every row made before them
        ("setting", "TEXT"),
        ("protagonist", "TEXT"),
        ("keywords", "TEXT"),
        ("why_chapters", "TEXT"),
        ("updated_at", "TEXT"),
    ),
    "outputs": (("profile", "TEXT"),),  # H-8b: 'tiny_story' for a video made on an engine-test install
    # T12 (08b-05, 03-06): what the site says a clip shows, the vector of that text, the file size, last use.
    "clips": (
        ("title", "TEXT"), ("tags", "TEXT"), ("size_bytes", "INTEGER"), ("embedding", "BLOB"),
        ("last_used_at", "TEXT"),
    ),
}


class Db:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            self._conn = conn
        return self._conn

    def migrate(self) -> None:
        sql = (contracts_dir() / "schema.sql").read_text(encoding="utf-8")
        conn = self.connect()
        conn.executescript(sql)
        for table, columns in _ADDED_COLUMNS.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns:
                if name not in have:
                    try:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    except sqlite3.OperationalError as e:
                        # another process migrated the same file between the check and this ALTER
                        if "duplicate column name" not in str(e):
                            raise

    def execute(self, sql: str, params: Sequence | Mapping = ()) -> sqlite3.Cursor:
        return self.connect().execute(sql, params)

    def executemany(self, sql: str, rows: Iterable[Sequence]) -> None:
        conn = self.connect()
        # the connection is in autocommit (isolation_level=None): `with conn:` would begin nothing, so the
        # transaction is explicit, and a failing row takes the earlier ones back with it
        conn.execute("BEGIN")
        try:
            conn.executemany(sql, rows)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def query(self, sql: str, params: Sequence | Mapping = ()) -> list[sqlite3.Row]:
        return list(self.connect().execute(sql, params).fetchall())

    def one(self, sql: str, params: Sequence | Mapping = ()) -> sqlite3.Row | None:
        return self.connect().execute(sql, params).fetchone()

    def backup(self, backup_dir: Path, keep: int = 14, today: date | None = None) -> Path:
        """The nightly copy `studio-<date>.db` (card db-integrity 4b.3), written whole and checked first.

        SQLite's backup API writes `studio-<date>.db.tmp`; the copy must pass `PRAGMA integrity_check` (a copy
        of a damaged page is as damaged as its source) before it is renamed over that date's file. Only then
        are the copies older than the newest `keep` deleted, and the `.tmp` a killed backup left. A copy that
        fails its check, or cannot be written whole (a full disk), is deleted and `BackupFailed` says why: the
        older copies all stay, and that date's earlier copy too."""
        from ns_common.dbrestore import check, is_damage_error

        today = today or datetime.now(UTC).date()
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"studio-{today:%Y%m%d}.db"
        tmp = target.with_name(target.name + ".tmp")
        try:
            tmp.unlink(missing_ok=True)
            dest = sqlite3.connect(tmp)
            try:
                self.connect().backup(dest)
            finally:
                dest.close()
            found = check(tmp, full=True, fixed=True)
            if found.verdict != "ok":
                failed = BackupFailed(f"the copy failed its check ({found.verdict}: {found.detail})")
                failed.damaged = found.verdict == "damaged"  # positive: the live file is checked in full next
                raise failed
            with open(tmp, "r+b") as fh:
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BackupFailed:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        except (OSError, sqlite3.Error) as e:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            failed = BackupFailed(f"the copy could not be written ({type(e).__name__}: {e})")
            failed.damaged = is_damage_error(e)  # SQLite answered CORRUPT while reading the live file
            raise failed from e
        existing = sorted(backup_dir.glob("studio-*.db"))
        stale = existing[:-keep] if len(existing) > keep else []
        for old in stale:
            old.unlink()
        for left in backup_dir.glob("studio-*.db.tmp"):  # a backup killed mid-way on another date
            with contextlib.suppress(OSError):
                left.unlink()
        return target

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Db:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class BackupFailed(Exception):
    """`Db.backup` made no copy (it failed its check, or could not be written); the older copies stay.
    `damaged`: the copy's full check answered damage (the source's pages are damaged)."""

    damaged = False


class UnusableDb(Db):
    """A database this process could not put right (NS-E209): every use raises that error.

    The dashboard keeps answering with it (503 and the sentence) instead of exiting, so the owner reads
    why and what to do; it never opens the file."""

    def __init__(self, path: Path, error: NsError) -> None:
        super().__init__(path)
        self.error = error

    def connect(self) -> sqlite3.Connection:
        raise self.error

    def migrate(self) -> None:
        raise self.error


class ReadingDb(Db):
    r"""A reading command's database in an install of ANOTHER version (card version-mismatch-writes,
    `homeguard.may_write` said False): opened read-only, never migrated, never checked or replaced
    (`ensure_sound` writes). Any failure, a write included, is NS-E128 with the reading sentence: nothing in
    that install was changed. `migrate` only opens it, so a file that cannot be read is said where a migrate
    would have failed, before the command prints anything."""

    def __init__(self, path: Path, home: Path) -> None:
        super().__init__(path)
        self.home = home

    def _refused(self, e: sqlite3.Error) -> Exception:
        from ns_common import homeguard

        return homeguard.read_refusal(self.home, self.path, e)

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            try:
                uri = Path(self.path).resolve().as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()  # the open is lazy: fail here
            except sqlite3.Error as e:
                raise self._refused(e) from e
            self._conn = conn
        return self._conn

    def migrate(self) -> None:
        self.connect()

    def execute(self, sql: str, params: Sequence | Mapping = ()) -> sqlite3.Cursor:
        try:
            return super().execute(sql, params)
        except sqlite3.Error as e:
            raise self._refused(e) from e

    def executemany(self, sql: str, rows: Iterable[Sequence]) -> None:
        try:
            super().executemany(sql, rows)
        except sqlite3.Error as e:
            raise self._refused(e) from e

    def query(self, sql: str, params: Sequence | Mapping = ()) -> list[sqlite3.Row]:
        try:
            return super().query(sql, params)
        except sqlite3.Error as e:
            raise self._refused(e) from e

    def one(self, sql: str, params: Sequence | Mapping = ()) -> sqlite3.Row | None:
        try:
            return super().one(sql, params)
        except sqlite3.Error as e:
            raise self._refused(e) from e


#: The files this process has already checked (`open_studio_db`): once per process and file.
_checked: set[str] = set()
_checked_lock = threading.Lock()


def open_studio_db(paths: Paths, log: NsLogger | None, *, note: Callable[[str], object]) -> Db:
    """The one opener of `studio.db` (card db-integrity): checked once per process before the first use.

    A damaged file is set aside and replaced by the newest good nightly copy, the videos made since then are
    put back in the Queue, and `note` leaves the owner's morning note NS-W213
    (`ns_common.dbrestore.ensure_sound`); NS-E209 when it cannot be replaced (another process has it open, a
    full disk). A file held by another program, or written by a newer program, is not damage: it is opened as
    before. Returns the `Db`, not yet connected; the caller migrates it as before.

    In an install of another version (card version-mismatch-writes): a `ReadingDb` for a reading command, not
    checked; NS-E128 for any other caller, before anything is opened (`homeguard.may_write`)."""
    from ns_common import homeguard
    from ns_common.dbrestore import ensure_sound

    if not homeguard.may_write(paths.home):
        return ReadingDb(paths.db_path, paths.home)
    key = os.path.normcase(os.path.abspath(paths.db_path))
    with _checked_lock:
        if key not in _checked:
            ensure_sound(paths, log, note)
            _checked.add(key)
    return Db(paths.db_path)


def open_assistant_db(paths: Paths, log: NsLogger | None, *, note: Callable[[str], object]) -> Db:
    """The opener of `assistant.db`: a damaged one is set aside in data/damaged and a new one starts (no copy
    of it is kept: its loss is the conversation history only), with a morning note. Another version's install:
    as `open_studio_db`."""
    from ns_common import homeguard
    from ns_common.dbrestore import ensure_assistant_sound

    if not homeguard.may_write(paths.home):
        return ReadingDb(paths.assistant_db, paths.home)
    key = os.path.normcase(os.path.abspath(paths.assistant_db))
    with _checked_lock:
        if key not in _checked:
            ensure_assistant_sound(paths, log, note)
            _checked.add(key)
    return Db(paths.assistant_db)
