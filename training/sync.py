"""Sync training sessions from Polar's AccessLink API (v4).

    python -m training.sync              # the last week or so (the regular sync)
    python -m training.sync --all        # full history, e.g. the first run
    python -m training.sync --dry-run    # report what would change, write nothing
    python -m training.sync --user NAME  # only this user (default: all who connected Polar)

Needs users who connected Polar, on the web app.

A newly connected user's history comes in through import_step, one chunk per
call, so that the web app can show progress and no request runs for long.

Speed: the API's session list carries none. A single-sport session gets Polar's
own figures from the per-day `statistics` feature (they exclude pauses, which
matters for pool swims); a multisport session has no single Polar figure, so its
average is distance over duration. Existing speeds are kept rather than refetched.

Routes: each sync ends by fetching those still missing, whatever their date, so
the maps find them stored. One that fails is left for the next sync.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests

from polar.accesslink import (
    AccessLinkClient,
    AccessLinkError,
    _extract_sessions,
    parse_session,
    sports_catalog,
)
from training.auth import normalize
from training.db import connect, transaction
from training.polar_token import DbTokenStore
from training.importing import START_TOLERANCE, attach_place, find_by_start, model_values
from training.models import TrainingSession, save_session, sessions
from training.routes import fetch_missing_routes

EARLIEST = dt.date(2010, 1, 1)
# Days of routes fetched per sync, at a request each: the web app's must not run for long.
ROUTE_DAYS = 45
# At most the days of routes a sync fetches, so that each step gets all of its own.
IMPORT_CHUNK = dt.timedelta(days=ROUTE_DAYS)
DEFAULT_OVERLAP_DAYS = 7  # re-read recent days: late uploads and edits in Flow
SPEED_STAT = "STATISTICS_TYPE_SPEED"


@dataclass(frozen=True)
class SyncResult:
    summary: str  # the line reported at the end
    fetched: int  # sessions Polar listed
    new: int  # of which were not stored yet, under any id

    def __str__(self) -> str:
        return self.summary


def sync(
    conn: sqlite3.Connection,
    user_id: int,
    since: dt.date | None = None,
    until: dt.date | None = None,
    *,
    dry_run: bool = False,
    geocode: bool = True,
    route_days: int | None = ROUTE_DAYS,
    report: Callable[[str], Any] = print,
) -> SyncResult:
    """Sync the user's sessions from `since` (default: a week before the latest
    one stored) to `until`, excluded (default: up to today), then fetch the
    missing routes of `route_days` days (None: all of them).

    Progress goes to `report`; returns the summary line and counts. Raises
    AccessLinkError when Polar refuses (token, maintenance, API error).
    """
    return PolarSync(conn, user_id, report).run(
        since, until, dry_run=dry_run, geocode=geocode, route_days=route_days
    )


def import_step(conn: sqlite3.Connection, user_id: int, *, report: Callable[[str], Any] = print) -> dt.date | None:
    """Import the next chunk of the user's history, going backwards.

    Returns the new polar_account.imported_from: None once the history is
    complete (back to EARLIEST). Two steps at once would import the same
    chunk twice, so a step whose chunk was done in the meantime does nothing.
    """
    imported_from = _imported_from(conn, user_id)
    if imported_from is None:
        return None
    start = max(imported_from - IMPORT_CHUNK, EARLIEST)
    sync(conn, user_id, start, imported_from, report=report)
    done = None if start <= EARLIEST else start
    with transaction(conn):
        if _imported_from(conn, user_id) == imported_from:
            conn.execute("UPDATE polar_account SET imported_from = ? WHERE user_id = ?", (done, user_id))
    return _imported_from(conn, user_id)


def _imported_from(conn: sqlite3.Connection, user_id: int) -> dt.date | None:
    row = conn.execute("SELECT imported_from FROM polar_account WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        raise AccessLinkError("Polar is not connected for this user")
    return row["imported_from"]


class PolarSync:
    def __init__(self, conn: sqlite3.Connection, user_id: int, report: Callable[[str], Any]) -> None:
        self.conn = conn
        self.user_id = user_id
        self.report = report
        self._client = AccessLinkClient(DbTokenStore(user_id))
        self._stats_by_day: dict[dt.date, dict[str, dict[str, Any]]] = {}

    def run(
        self, since: dt.date | None, until: dt.date | None, *, dry_run: bool, geocode: bool, route_days: int | None
    ) -> SyncResult:
        catalog = sports_catalog(self._client)
        since = since or self._default_since()
        until = until or dt.date.today() + dt.timedelta(days=1)
        self.report(f"fetching sessions from {since} to {until}...")
        payloads = self._client.training_sessions(since, until)

        counts = {"new": 0, "linked": 0, "updated": 0, "unchanged": 0, "geocoded": 0}
        for payload in payloads:
            outcome, changes, session = self._sync_one(payload, catalog, dry_run)
            counts[outcome] += 1
            if outcome in ("linked", "updated") and changes:
                self.report(f"  {session}: {', '.join(changes)}")
            if session and not dry_run and geocode:
                counts["geocoded"] += attach_place(self.conn, session)

        prefix = "[dry run] would sync" if dry_run else "synced"
        summary = (
            f"{prefix} {len(payloads)} sessions: {counts['new']} new, "
            f"{counts['linked']} linked to existing rows, {counts['updated']} updated, "
            f"{counts['unchanged']} unchanged, {counts['geocoded']} geocoded"
        )
        if not dry_run:
            summary += f", {self._fetch_routes(route_days)} routes fetched"
        self.report(summary)
        return SyncResult(summary, len(payloads), counts["new"])

    def _fetch_routes(self, max_days: int | None) -> int:
        """The sessions are in by now: a failure here must not lose the sync."""
        try:
            return fetch_missing_routes(self.conn, self.user_id, self._client, max_days)
        except (AccessLinkError, requests.RequestException) as exc:
            self.report(f"  routes left for the next sync: {exc}")
            return 0

    def _default_since(self) -> dt.date:
        latest = self.conn.execute(
            "SELECT max(local_date) FROM training_trainingsession WHERE user_id = ?", (self.user_id,)
        ).fetchone()[0]
        if not latest:  # an aggregate: SQLite returns the stored text
            return EARLIEST
        return dt.date.fromisoformat(latest) - dt.timedelta(days=DEFAULT_OVERLAP_DAYS)

    def _sync_one(self, payload, catalog, dry_run):
        fields = parse_session(payload, catalog)
        multisport = len(payload.get("exercises") or []) > 1

        found = sessions(
            self.conn, "user_id = ? AND accesslink_id = ?", (self.user_id, fields["accesslink_id"])
        )
        session = found[0] if found else None
        linked_now = False
        if session is None:
            session = find_by_start(self.conn, self.user_id, fields["started_at"], unlinked=True)
            linked_now = session is not None
        is_new = session is None

        values = model_values(fields)
        values.update(accesslink_id=fields["accesslink_id"], exercise_id=fields["exercise_id"])
        if multisport:
            values.pop("max_speed_kmh")  # only known per leg
        elif is_new or session.avg_speed_kmh is None:
            values["avg_speed_kmh"], values["max_speed_kmh"] = self._polar_speed(
                fields, values["avg_speed_kmh"]
            )
        else:
            # Already holds Polar's own figures, identical to what statistics returns.
            values.pop("avg_speed_kmh")
            values.pop("max_speed_kmh")

        if is_new:
            session = TrainingSession(user_id=self.user_id, **values)
            if not dry_run:
                save_session(self.conn, session)
            return "new", [], session

        values.pop("note")  # the API's list carries no notes; keep any we have
        changes = [
            name
            for name, value in values.items()
            if name not in ("accesslink_id", "exercise_id") and _differs(getattr(session, name), value)
        ]
        # Only differing fields are written, so equal-but-less-precise API values
        # (start times to the second) never overwrite what is stored.
        written = [*changes, "accesslink_id", "exercise_id"]
        for name in written:
            setattr(session, name, values[name])
        if not dry_run and (changes or linked_now):
            save_session(self.conn, session, written)
        if linked_now:
            return "linked", changes, session
        return ("updated" if changes else "unchanged"), changes, session

    def _polar_speed(self, fields, fallback_avg) -> tuple[float | None, float | None]:
        """Polar's avg/max speed from the statistics feature, one request per day."""
        day = fields["started_local"].date()
        if day not in self._stats_by_day:
            payload = self._client.get(
                "/training-sessions/list",
                **{
                    "from": f"{day.isoformat()}T00:00:00",
                    "to": f"{(day + dt.timedelta(days=1)).isoformat()}T00:00:00",
                    "features": ["statistics"],
                },
            )
            self._stats_by_day[day] = {
                s["identifier"]["id"]: s for s in _extract_sessions(payload)
            }
        session = self._stats_by_day[day].get(str(fields["accesslink_id"]))
        for exercise in (session or {}).get("exercises") or []:
            for stat in (exercise.get("statistics") or {}).get("statistics") or []:
                if stat.get("type") == SPEED_STAT:
                    return stat.get("avg"), stat.get("max")
        return fallback_avg, None


def _differs(current: Any, new: Any) -> bool:
    if isinstance(current, dt.datetime) and isinstance(new, dt.datetime):
        return abs(current - new) > START_TOLERANCE
    if isinstance(current, float) and isinstance(new, (int, float)):
        # Flow stores float32 (1611.340087...), the API rounds (1611.34).
        return abs(current - new) > 0.01
    if isinstance(current, dt.timedelta) and isinstance(new, dt.timedelta):
        return abs((current - new).total_seconds()) >= 0.001
    return current != new


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Sync training sessions from the Polar AccessLink API")
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--since", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    window.add_argument("--all", action="store_true", help="the whole history")
    parser.add_argument("--user", metavar="NAME", help="only this user")
    parser.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    parser.add_argument("--no-geocode", action="store_true")
    args = parser.parse_args(argv)

    failed = False
    with connect() as conn:
        users = conn.execute(
            "SELECT id, username FROM app_user JOIN polar_account ON user_id = app_user.id"
            + (" WHERE username = ?" if args.user else "")
            + " ORDER BY id",
            (normalize(args.user),) if args.user else (),
        ).fetchall()
        if not users:
            sys.exit(f"error: {'no user' if args.user else 'nobody'} with Polar connected")
        for user in users:
            print(f"--- {user['username']}")
            try:
                sync(
                    conn,
                    user["id"],
                    EARLIEST if args.all else args.since,
                    dry_run=args.dry_run,
                    geocode=not args.no_geocode,
                    route_days=None,
                )
            except AccessLinkError as exc:
                print(f"error: {exc}", file=sys.stderr)
                failed = True
                continue
            if args.all and not args.dry_run:  # the whole history is in
                conn.execute("UPDATE polar_account SET imported_from = NULL WHERE user_id = ?", (user["id"],))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
