"""Send the local sessions, routes and heatmap lines to the Fly.io database:
fly_import the other way round.

    python -m training.fly_export push
        --dry-run       # say what would change on Fly, write nothing
        --user NAME     # only this user (repeatable)

push builds an export of the local database, uploads it to the machine with
this file, and runs the merge there (the `apply` command), then deletes both.
Before a real merge it backs the live database up on the volume, as
/data/backup-before-export-YYYYMMDD-HHMMSS.sqlite3 (delete old ones by hand).

The export holds the sessions, places, routes and heatmap lines, and only
the usernames of the accounts: no passwords, logins nor Polar tokens. On Fly:

- users are matched by username; local users with no account there are skipped;
- sessions are matched by their Polar ids (polar_id, accesslink_id): new ones
  are added, known ones take the local values when the local row was updated
  later (updated_at); Fly's ids are kept;
- a session deleted locally is deleted on Fly: one in the latest dump
  (data/fly-*.sqlite3, Fly's sessions as of the last fly_import download)
  that is no longer in the local database. Sessions Fly synced after that
  dump are not in it, so they stay;
- places are matched by their coordinates; routes replace Fly's only when
  fetched later; heatmap lines go with the route they were built from.

Nothing else is copied: not the accounts, logins, nor polar_account.

The apply side runs on the machine from /tmp, outside the app's package, so
this module imports only the standard library at the top.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

SESSION_KEYS = ("polar_id", "accesslink_id")
HEATMAP = "training_route_heatmap"
REMOTE_DIR = "/tmp"


# --- Here: the export ---


def build_export(target: Path, base: Path | None) -> int:
    """Write the export at target; returns how many sessions it deletes on Fly."""
    from .db import database_path

    conn = sqlite3.connect(f"file:{database_path()}?mode=ro", uri=True)
    try:
        conn.execute("ATTACH DATABASE ? AS out", (f"file:{target}?mode=rwc",))
        conn.executescript(
            """
            CREATE TABLE out.app_user AS SELECT id, username FROM main.app_user;
            CREATE TABLE out.training_place AS SELECT * FROM main.training_place;
            CREATE TABLE out.training_trainingsession AS SELECT * FROM main.training_trainingsession;
            CREATE TABLE out.training_route AS SELECT * FROM main.training_route;
            CREATE TABLE out.export_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE out.export_deleted (
                username TEXT, polar_id TEXT, accesslink_id TEXT, started_at TEXT, sport TEXT
            );
            """
        )
        heatmap_sql = conn.execute(
            "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = ?", (HEATMAP,)
        ).fetchone()
        if heatmap_sql:  # its definition too: Fly may not have the table yet
            conn.execute(f"CREATE TABLE out.{HEATMAP} AS SELECT * FROM main.{HEATMAP}")
            conn.execute("INSERT INTO out.export_meta VALUES ('heatmap_sql', ?)", heatmap_sql)
        if base:
            conn.execute("ATTACH DATABASE ? AS base", (f"file:{base}?mode=ro",))
            conn.execute(
                "INSERT INTO out.export_deleted"
                " SELECT u.username, s.polar_id, s.accesslink_id, s.started_at, s.sport"
                " FROM base.training_trainingsession s JOIN base.app_user u ON u.id = s.user_id"
                " WHERE (s.polar_id IS NOT NULL OR s.accesslink_id IS NOT NULL)"
                " AND NOT EXISTS (SELECT 1 FROM main.training_trainingsession l"
                "   WHERE l.polar_id = s.polar_id OR l.accesslink_id = s.accesslink_id)"
            )
        conn.commit()
        return conn.execute("SELECT count(*) FROM out.export_deleted").fetchone()[0]
    finally:
        conn.close()


def push(usernames: list[str], *, dry_run: bool) -> None:
    from .fly_import import _fly, latest_dump, started_machine

    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}"
    base = latest_dump(required=False)
    with tempfile.TemporaryDirectory() as tmp:
        export = Path(tmp) / f"fly-export-{stamp}.sqlite3"
        deleted = build_export(export, base)
        print(
            f"Export built ({export.stat().st_size // 1024} KB)"
            + (f"; {deleted} sessions deleted since {base.name}" if base else "; no dump in data/, so no deletions")
        )
        machine = started_machine()
        if not dry_run:
            backup = f"/data/backup-before-export-{stamp}.sqlite3"
            print(f"Backing the Fly database up to {backup}...")
            _fly("ssh", "console", "--machine", machine, "-C", f"python -m training.db backup {backup}")
        remote_export = f"{REMOTE_DIR}/{export.name}"
        remote_script = f"{REMOTE_DIR}/fly_export-{stamp}.py"
        try:
            print("Uploading...")
            _fly("sftp", "put", "--machine", machine, str(export), remote_export)
            _fly("sftp", "put", "--machine", machine, __file__, remote_script)
            command = ["python", remote_script, "apply", remote_export]
            command += ["--dry-run"] if dry_run else []
            for name in usernames:
                command += ["--user", name]
            _fly("ssh", "console", "--machine", machine, "-C", " ".join(command))
        finally:
            _fly("ssh", "console", "--machine", machine, "-C", f"rm -f {remote_export} {remote_script}")


# --- On the machine: the merge ---


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def apply(export: Path, usernames: list[str], *, dry_run: bool, db_path: str | None = None) -> None:
    src = sqlite3.connect(f"file:{export}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    # Raw values, no converters: timestamps compare as text, in their one fixed format.
    dst = sqlite3.connect(db_path or os.environ["TRAINING_DB_PATH"], autocommit=True, timeout=10)
    dst.row_factory = sqlite3.Row
    dst.execute("PRAGMA foreign_keys = ON")

    local_users = {row["username"]: row["id"] for row in src.execute("SELECT id, username FROM app_user")}
    fly_users = {row["username"]: row["id"] for row in dst.execute("SELECT id, username FROM app_user")}
    unknown = [name for name in usernames if name not in local_users]
    if unknown:
        sys.exit(f"error: no local user {', '.join(unknown)}")
    wanted = usernames or sorted(local_users)

    session_cols = [
        c for c in _columns(src, "training_trainingsession")
        if c in _columns(dst, "training_trainingsession") and c not in ("id", "user_id", "place_id")
    ]
    place_cols = [c for c in _columns(src, "training_place") if c in _columns(dst, "training_place") and c != "id"]
    heatmap_sql = src.execute("SELECT value FROM export_meta WHERE key = 'heatmap_sql'").fetchone()

    dst.execute("BEGIN IMMEDIATE")
    try:
        if heatmap_sql and not _has_table(dst, HEATMAP):
            print(f"Creating {HEATMAP}")
            dst.execute(heatmap_sql[0])
        copy_heatmap = heatmap_sql is not None

        place_ids: dict[int, int] = {}  # local id -> Fly id

        def fly_place(local_id: int | None) -> int | None:
            if local_id is None:
                return None
            if local_id not in place_ids:
                place = src.execute("SELECT * FROM training_place WHERE id = ?", (local_id,)).fetchone()
                dst.execute(
                    f"INSERT INTO training_place ({', '.join(place_cols)})"
                    f" VALUES ({', '.join('?' * len(place_cols))})"
                    " ON CONFLICT (latitude, longitude) DO NOTHING",
                    [place[c] for c in place_cols],
                )
                place_ids[local_id] = dst.execute(
                    "SELECT id FROM training_place WHERE latitude = ? AND longitude = ?",
                    (place["latitude"], place["longitude"]),
                ).fetchone()["id"]
            return place_ids[local_id]

        def matching(keys: list[tuple[str, str]]) -> list[sqlite3.Row]:
            return dst.execute(
                "SELECT id, user_id, updated_at FROM training_trainingsession WHERE "
                + " OR ".join(f"{k} = ?" for k, _ in keys),
                [v for _, v in keys],
            ).fetchall()

        for username in wanted:
            if username not in fly_users:
                print(f"{username}: no account on Fly, skipped")
                continue
            user_id = fly_users[username]
            added = updated = same = routes = lines = skipped = 0
            for session in src.execute(
                "SELECT * FROM training_trainingsession WHERE user_id = ? ORDER BY started_at",
                (local_users[username],),
            ):
                keys = [(k, session[k]) for k in SESSION_KEYS if session[k] is not None]
                if not keys:
                    skipped += 1  # nothing to match it by
                    continue
                matches = matching(keys)
                if len(matches) > 1 or (matches and matches[0]["user_id"] != user_id):
                    print(f"{username}: session {session['started_at']} conflicts with rows on Fly, skipped")
                    skipped += 1
                    continue
                values = [session[c] for c in session_cols] + [user_id, fly_place(session["place_id"])]
                if not matches:
                    fly_id = dst.execute(
                        f"INSERT INTO training_trainingsession ({', '.join(session_cols)}, user_id, place_id)"
                        f" VALUES ({', '.join('?' * (len(session_cols) + 2))})",
                        values,
                    ).lastrowid
                    added += 1
                else:
                    fly_id = matches[0]["id"]
                    if session["updated_at"] > matches[0]["updated_at"]:
                        dst.execute(
                            f"UPDATE training_trainingsession SET {', '.join(f'{c} = ?' for c in session_cols)},"
                            " user_id = ?, place_id = ? WHERE id = ?",
                            [*values, fly_id],
                        )
                        updated += 1
                    else:
                        same += 1
                route = src.execute(
                    "SELECT segments, fetched_at FROM training_route WHERE session_id = ?", (session["id"],)
                ).fetchone()
                if route:
                    routes += dst.execute(
                        "INSERT INTO training_route (session_id, segments, fetched_at) VALUES (?, ?, ?)"
                        " ON CONFLICT (session_id) DO UPDATE"
                        " SET segments = excluded.segments, fetched_at = excluded.fetched_at"
                        " WHERE excluded.fetched_at > training_route.fetched_at",
                        (fly_id, route["segments"], route["fetched_at"]),
                    ).rowcount
                heat = copy_heatmap and src.execute(
                    f"SELECT lines, fetched_at FROM {HEATMAP} WHERE session_id = ?", (session["id"],)
                ).fetchone()
                if heat:  # only lines built from the very route Fly now has
                    lines += dst.execute(
                        f"INSERT INTO {HEATMAP} (session_id, lines, fetched_at)"
                        " SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM training_route"
                        "   WHERE session_id = ? AND fetched_at = ?)"
                        " ON CONFLICT (session_id) DO UPDATE"
                        " SET lines = excluded.lines, fetched_at = excluded.fetched_at"
                        f" WHERE excluded.fetched_at != {HEATMAP}.fetched_at",
                        (fly_id, heat["lines"], heat["fetched_at"], fly_id, heat["fetched_at"]),
                    ).rowcount

            deleted = []
            for gone in src.execute("SELECT * FROM export_deleted WHERE username = ?", (username,)):
                keys = [(k, gone[k]) for k in SESSION_KEYS if gone[k] is not None]
                for match in matching(keys):
                    if match["user_id"] == user_id:
                        dst.execute("DELETE FROM training_trainingsession WHERE id = ?", (match["id"],))
                        deleted.append(f"{gone['started_at'][:10]} {gone['sport']}")
            print(
                f"{username}: {added} sessions added, {updated} updated, {same} unchanged,"
                f" {len(deleted)} deleted, {routes} routes and {lines} heatmap lines copied"
                + (f", {skipped} skipped" if skipped else "")
            )
            for what in deleted:
                print(f"  deleted: {what}")
    except BaseException:
        dst.execute("ROLLBACK")
        raise
    if dry_run:
        dst.execute("ROLLBACK")
        print("Dry run: nothing written.")
    else:
        dst.execute("COMMIT")
        print("Done.")
    src.close()
    dst.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Copy the local sessions, routes and heatmap lines to Fly.io")
    commands = parser.add_subparsers(dest="command", required=True)
    push_cmd = commands.add_parser("push", help="export the local database and merge it into Fly's")
    apply_cmd = commands.add_parser("apply", help="(on the machine) merge an export into the database")
    apply_cmd.add_argument("file", type=Path)
    for cmd in (push_cmd, apply_cmd):
        cmd.add_argument("--user", action="append", default=[], help="only this user (repeatable)")
        cmd.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(line_buffering=True)  # in order with fly's own output when piped
    if args.command == "push":
        push(args.user, dry_run=args.dry_run)
    else:
        apply(args.file, args.user, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
