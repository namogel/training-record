"""The SQLite database.

    python -m training.db init           # create the tables, or add the missing ones
    python -m training.db backup FILE    # consistent copy of the live database
    python -m training.db restore FILE   # replace the database's contents with FILE's

Backup and restore go through SQLite's online backup API, so they are safe
while the app is running; restore is how a copied-in file (e.g. uploaded to
the Fly volume) becomes the live database.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = Path(__file__).with_name("schema.sql")

load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_PATH = PROJECT_ROOT / "data" / "training.sqlite3"


# Column types in schema.sql that come back as Python values. Timestamps are
# stored as UTC text in one fixed format, so they sort and compare as strings
# (range queries depend on it); durations as seconds.
def _timestamp_text(value: dt.datetime) -> str:
    if value.tzinfo is None:
        raise ValueError(f"naive datetime {value!r}: store instants as aware datetimes")
    return value.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


sqlite3.register_adapter(dt.datetime, _timestamp_text)
sqlite3.register_adapter(dt.date, dt.date.isoformat)
sqlite3.register_adapter(dt.timedelta, dt.timedelta.total_seconds)
sqlite3.register_adapter(list, json.dumps)
sqlite3.register_converter("json", json.loads)
sqlite3.register_converter("timestamp", lambda b: dt.datetime.fromisoformat(b.decode()))
sqlite3.register_converter("date", lambda b: dt.date.fromisoformat(b.decode()))
sqlite3.register_converter("duration", lambda b: dt.timedelta(seconds=float(b)))
sqlite3.register_converter("boolean", lambda b: b != b"0")


def database_path() -> Path:
    return Path(os.environ.get("TRAINING_DB_PATH") or DEFAULT_PATH)


def _open(path: Path | None = None) -> sqlite3.Connection:
    path = path or database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, autocommit=True, detect_types=sqlite3.PARSE_DECLTYPES, timeout=10)
    conn.row_factory = sqlite3.Row
    # WAL lets the page read while a sync writes; NORMAL is durable enough there.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """A connection in autocommit, so each write stands on its own; closed on exit."""
    conn = _open()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """BEGIN IMMEDIATE: takes the write lock up front, so what is read inside
    cannot change before the transaction writes (other writers wait)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def init() -> None:
    with connect() as conn:
        _add_session_owner(conn)
        _add_session_legs(conn)
        conn.executescript(SCHEMA.read_text())
        _move_polar_token(conn)


def _add_session_legs(conn: sqlite3.Connection) -> None:
    """For a database from before legs were stored; `training.sync --all` fills them."""
    columns = _columns(conn, "training_trainingsession")
    if columns and "legs" not in columns:
        conn.execute("ALTER TABLE training_trainingsession ADD COLUMN legs json")


# --- From one user to several ---
# A database from before signups had sessions without owner and one Polar
# token for the whole app: both go to its only user.


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _only_user(conn: sqlite3.Connection, what: str) -> int:
    ids = [row["id"] for row in conn.execute("SELECT id FROM app_user")]
    if len(ids) != 1:
        sys.exit(
            f"error: {what} must go to the only user, but there are {len(ids)} users."
            " Create exactly one (python -m training.auth add-user NAME), then init again."
        )
    return ids[0]


def _add_session_owner(conn: sqlite3.Connection) -> None:
    columns = _columns(conn, "training_trainingsession")
    if not columns or "user_id" in columns:  # a new database, or already done
        return
    with transaction(conn):
        conn.execute(
            "ALTER TABLE training_trainingsession"
            " ADD COLUMN user_id INTEGER REFERENCES app_user (id) ON DELETE CASCADE"
        )
        if conn.execute("SELECT 1 FROM training_trainingsession LIMIT 1").fetchone():
            owner = _only_user(conn, "the existing sessions")
            conn.execute("UPDATE training_trainingsession SET user_id = ?", (owner,))


def _move_polar_token(conn: sqlite3.Connection) -> None:
    """The old single-row polar_token table becomes the only user's polar_account.

    Their history is already imported, so imported_from is NULL.
    """
    if not _columns(conn, "polar_token"):
        return
    from polar.accesslink import polar_user_id  # only here: polar is otherwise a layer above

    with transaction(conn):
        row = conn.execute("SELECT token, updated_at FROM polar_token").fetchone()
        if row:
            owner = _only_user(conn, "the Polar token")
            conn.execute(
                "INSERT INTO polar_account (user_id, polar_user_id, token, imported_from, updated_at)"
                " VALUES (?, ?, ?, NULL, ?)",
                (owner, polar_user_id(json.loads(row["token"])), row["token"], row["updated_at"]),
            )
        conn.execute("DROP TABLE polar_token")


def backup(target: Path) -> None:
    out = sqlite3.connect(target)
    try:
        with connect() as conn:
            conn.backup(out)
    finally:
        out.close()


def restore(source: Path) -> None:
    if not source.is_file():
        sys.exit(f"error: no file at {source}")
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        with connect() as conn:
            src.backup(conn)
    finally:
        src.close()


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["init"]:
            init()
        case ["backup", target]:
            backup(Path(target))
        case ["restore", source]:
            restore(Path(source))
        case _:
            sys.exit(__doc__.split("\n\n")[1])
