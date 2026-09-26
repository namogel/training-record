"""Fill in missing Polar Flow ids, so every session gets its "Polar" link.

    python -m training.flow_ids NAME              # NAME's sessions without a Flow id
    python -m training.flow_ids NAME --dry-run    # report the matches, write nothing

AccessLink never gives the Flow id, so this reads Flow's own calendar with a
browser session cookie: log in to flow.polar.com as that user, open the developer tools'
Network tab, and copy the Cookie request header of any flow.polar.com request.
The cookie is read from POLAR_COOKIE if set, otherwise prompted for, and never
stored. To fill the deployed database, run it on the Fly machine:

    fly ssh console --pty -C "python -m training.flow_ids NAME"

Sessions are matched on their local start time, within the sync's tolerance.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import os
import sqlite3
import sys

from polar.flow import FlowClient, FlowError
from training.auth import get_user, normalize
from training.db import connect
from training.importing import START_TOLERANCE
from training.models import save_session, sessions


def fill_flow_ids(conn: sqlite3.Connection, user_id: int, client: FlowClient, *, dry_run: bool = False) -> str:
    missing = sessions(conn, "user_id = ? AND polar_id IS NULL", (user_id,))
    if not missing:
        return "every session already has a Flow id"
    start = min(s.local_date for s in missing) - dt.timedelta(days=1)
    end = max(s.local_date for s in missing) + dt.timedelta(days=1)
    print(f"{len(missing)} sessions without a Flow id; reading Flow's calendar {start}..{end}...")
    calendar = client.sessions(start, end)
    taken = {row[0] for row in conn.execute("SELECT polar_id FROM training_trainingsession WHERE polar_id IS NOT NULL")}

    filled = 0
    unmatched = []
    for session in sorted(missing, key=lambda s: s.started_at):
        local = session.started_local
        candidates = [
            flow_id
            for flow_id, flow_start in calendar
            if abs(flow_start - local) <= START_TOLERANCE and flow_id not in taken
        ]
        if len(candidates) != 1:
            unmatched.append(f"  {session} {local:%H:%M:%S}: {len(candidates)} Flow matches")
            continue
        session.polar_id = candidates[0]
        taken.add(session.polar_id)
        filled += 1
        print(f"  {session} {local:%H:%M:%S} -> {session.polar_id}")
        if not dry_run:
            save_session(conn, session, ["polar_id"])

    for line in unmatched:
        print(line)
    prefix = "[dry run] would fill" if dry_run else "filled"
    return f"{prefix} {filled} Flow ids, {len(unmatched)} sessions left unmatched"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Fill in missing Polar Flow ids from Flow's calendar")
    parser.add_argument("user", metavar="NAME", help="whose sessions: the Flow account the cookie is for")
    parser.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = parser.parse_args(argv)

    with connect() as conn:
        user = get_user(conn, username=args.user)
        if user is None:
            sys.exit(f"error: no user named {normalize(args.user)!r}")
        cookie = os.environ.get("POLAR_COOKIE") or getpass.getpass("Flow Cookie header: ")
        try:
            print(fill_flow_ids(conn, user.id, FlowClient(cookie), dry_run=args.dry_run))
        except FlowError as exc:
            sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
