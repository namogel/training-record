"""Bring the training sessions, their routes (circuits) and the competitions
from Fly.io into the local database, in two steps.

    python -m training.fly_import download [FILE]   # dump the Fly database into data/
    python -m training.fly_import import [FILE]     # merge a dump (default: the latest)
        --dry-run       # say what would change, write nothing
        --user NAME     # only this user (repeatable)

download makes a copy of the deployed database on the machine (training.db
backup, safe while the app runs) and fetches it with `fly sftp`, as
data/fly-YYYYMMDD-HHMMSS.sqlite3. The dumps are kept: delete old ones by hand.

import merges a dump into the local database:

- users are matched by username; production users with no local account are
  skipped (create them locally first);
- sessions are matched by their Polar ids (polar_id, accesslink_id): new ones
  are added, known ones take production's values; local ids are kept;
- places are matched by their coordinates, routes follow their session and
  replace a local one only when fetched later;
- competitions are matched by name, and their details follow their session,
  results file included: the side edited last wins. Unflagging a session is
  not copied: do it on both sides.

Nothing else is copied: not the accounts, logins, nor polar_account. The
Polar refresh token rotates at each use, so a production token copied here
would break the deployed sync at the first local one.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from .db import PROJECT_ROOT, connect, transaction
from .fly_export import SESSION_KEYS, _columns, merge_competitions

REMOTE_COPY = "/tmp/fly-import.sqlite3"
DUMPS = PROJECT_ROOT / "data"
DUMP_PREFIX = "fly-"


def _fly(*args: str, capture: bool = False) -> str:
    if not shutil.which("fly"):
        sys.exit("error: the fly command is not installed (https://fly.io/docs/flyctl/install/)")
    run = subprocess.run(["fly", *args], cwd=PROJECT_ROOT, text=True, capture_output=capture)
    if run.returncode:
        sys.exit(f"error: fly {' '.join(args)} failed" + (f"\n{run.stderr.strip()}" if capture else ""))
    return run.stdout if capture else ""


def started_machine() -> str:
    """The app's machine id, started if it was stopped."""
    machines = json.loads(_fly("machines", "list", "--json", capture=True))
    if not machines:
        sys.exit("error: the Fly app has no machine")
    machine = machines[0]
    if machine["state"] != "started":  # auto-stopped when idle; ssh does not wake it
        print(f"Starting machine {machine['id']} ({machine['state']})...")
        _fly("machine", "start", machine["id"])
        _fly("machine", "wait", machine["id"], "--state", "started")
    return machine["id"]


def download(target: Path) -> None:
    """A consistent copy of the deployed database, saved at target."""
    machine = started_machine()
    print("Copying the database on the machine...")
    _fly("ssh", "console", "--machine", machine, "-C", f"python -m training.db backup {REMOTE_COPY}")
    try:
        print("Downloading it...")
        _fly("sftp", "get", "--machine", machine, REMOTE_COPY, str(target))
    finally:
        _fly("ssh", "console", "--machine", machine, "-C", f"rm -f {REMOTE_COPY}")


def merge(source: Path, usernames: list[str], *, dry_run: bool) -> None:
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    with connect() as dst:
        local_users = {row["username"]: row["id"] for row in dst.execute("SELECT id, username FROM app_user")}
        remote_users = {row["username"]: row["id"] for row in src.execute("SELECT id, username FROM app_user")}
        wanted = usernames or sorted(remote_users)
        unknown = [name for name in usernames if name not in remote_users]
        if unknown:
            sys.exit(f"error: no user {', '.join(unknown)} on Fly")

        # Only the columns both databases have: either may be a version ahead.
        session_cols = [
            c for c in _columns(src, "training_trainingsession")
            if c in _columns(dst, "training_trainingsession") and c not in ("id", "user_id", "place_id")
        ]
        place_cols = [
            c for c in _columns(src, "training_place") if c in _columns(dst, "training_place") and c != "id"
        ]

        with transaction(dst):
            place_ids: dict[int, int] = {}  # production id -> local id

            def local_place(remote_id: int | None) -> int | None:
                if remote_id is None:
                    return None
                if remote_id not in place_ids:
                    place = src.execute("SELECT * FROM training_place WHERE id = ?", (remote_id,)).fetchone()
                    dst.execute(
                        f"INSERT INTO training_place ({', '.join(place_cols)})"
                        f" VALUES ({', '.join('?' * len(place_cols))})"
                        " ON CONFLICT (latitude, longitude) DO NOTHING",
                        [place[c] for c in place_cols],
                    )
                    place_ids[remote_id] = dst.execute(
                        "SELECT id FROM training_place WHERE latitude = ? AND longitude = ?",
                        (place["latitude"], place["longitude"]),
                    ).fetchone()["id"]
                return place_ids[remote_id]

            for username in wanted:
                if username not in local_users:
                    print(f"{username}: no local account, skipped")
                    continue
                user_id = local_users[username]
                added = updated = routes = skipped = 0
                session_ids: dict[int, int] = {}  # production id -> local id
                for session in src.execute(
                    "SELECT * FROM training_trainingsession WHERE user_id = ? ORDER BY started_at",
                    (remote_users[username],),
                ):
                    keys = [(k, session[k]) for k in SESSION_KEYS if session[k] is not None]
                    if not keys:
                        skipped += 1  # never happens with Polar imports: nothing to match it by
                        continue
                    matches = dst.execute(
                        "SELECT id, user_id FROM training_trainingsession WHERE "
                        + " OR ".join(f"{k} = ?" for k, _ in keys),
                        [v for _, v in keys],
                    ).fetchall()
                    if len(matches) > 1 or (matches and matches[0]["user_id"] != user_id):
                        print(f"{username}: session {session['started_at']} conflicts with local rows, skipped")
                        skipped += 1
                        continue
                    values = [session[c] for c in session_cols] + [user_id, local_place(session["place_id"])]
                    if matches:
                        local_id = matches[0]["id"]
                        dst.execute(
                            f"UPDATE training_trainingsession SET {', '.join(f'{c} = ?' for c in session_cols)},"
                            " user_id = ?, place_id = ? WHERE id = ?",
                            [*values, local_id],
                        )
                        updated += 1
                    else:
                        local_id = dst.execute(
                            f"INSERT INTO training_trainingsession ({', '.join(session_cols)}, user_id, place_id)"
                            f" VALUES ({', '.join('?' * (len(session_cols) + 2))})",
                            values,
                        ).lastrowid
                        added += 1
                    session_ids[session["id"]] = local_id
                    route = src.execute(
                        "SELECT segments, fetched_at FROM training_route WHERE session_id = ?", (session["id"],)
                    ).fetchone()
                    if route:
                        routes += dst.execute(
                            "INSERT INTO training_route (session_id, segments, fetched_at) VALUES (?, ?, ?)"
                            " ON CONFLICT (session_id) DO UPDATE"
                            " SET segments = excluded.segments, fetched_at = excluded.fetched_at"
                            " WHERE excluded.fetched_at > training_route.fetched_at",
                            (local_id, route["segments"], route["fetched_at"]),
                        ).rowcount
                details = merge_competitions(src, dst, remote_users[username], user_id, session_ids)
                print(
                    f"{username}: {added} sessions added, {updated} updated,"
                    f" {routes} routes and {details} competitions copied"
                    + (f", {skipped} skipped" if skipped else "")
                )
            if dry_run:
                raise _DryRun
    src.close()


class _DryRun(Exception):
    """Rolls the merge's transaction back."""


def latest_dump(required: bool = True) -> Path | None:
    dumps = sorted(DUMPS.glob(f"{DUMP_PREFIX}*.sqlite3"))
    if not dumps:
        if not required:
            return None
        sys.exit("error: no dump in data/: run `python -m training.fly_import download` first")
    return dumps[-1]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Copy the sessions, routes and competitions of the Fly.io database into the local one")
    commands = parser.add_subparsers(dest="command", required=True)
    down = commands.add_parser("download", help="save a dump of the Fly database in data/")
    down.add_argument("file", nargs="?", type=Path, help="where to save it instead")
    imp = commands.add_parser("import", help="merge a dump into the local database")
    imp.add_argument("file", nargs="?", type=Path, help="the dump (default: the latest in data/)")
    imp.add_argument("--user", action="append", default=[], help="only this user (repeatable)")
    imp.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(line_buffering=True)  # in order with fly's own output when piped

    if args.command == "download":
        target = args.file or DUMPS / f"{DUMP_PREFIX}{dt.datetime.now():%Y%m%d-%H%M%S}.sqlite3"
        if target.exists():
            sys.exit(f"error: {target} exists already")
        target.parent.mkdir(parents=True, exist_ok=True)
        download(target)
        # The copy keeps the live database's WAL mode, which would leave -wal and
        # -shm files beside it at each read: a dump is one plain file instead.
        dump = sqlite3.connect(target)
        dump.execute("PRAGMA journal_mode = DELETE")
        dump.close()
        print(f"Saved {target}")
    else:
        source = args.file or latest_dump()
        if not source.is_file():
            sys.exit(f"error: no file at {source}")
        print(f"Importing {source}")
        try:
            merge(source, args.user, dry_run=args.dry_run)
        except _DryRun:
            print("Dry run: nothing written.")


if __name__ == "__main__":
    main()
