"""Helpers for turning parsed Polar sessions into TrainingSession rows.

Sessions imported before the API sync carry Flow ids but no AccessLink ids, so
the sync links them on their start instant, which both sources agree on to the second.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import sqlite3

from .geocode import resolve_place
from .models import TrainingSession, save_session, sessions

START_TOLERANCE = dt.timedelta(seconds=2)

# Parsed fields copied onto the model as-is, whatever the source.
COMMON_FIELDS = (
    "started_at",
    "timezone_offset_minutes",
    "distance_m",
    "ascent_m",
    "descent_m",
    "calories",
    "hr_avg",
    "hr_max",
    "latitude",
    "longitude",
    "legs",
)


def model_values(fields: dict[str, Any]) -> dict[str, Any]:
    """Model field values from a session parsed by polar.accesslink.parse_session."""
    values = {name: fields[name] for name in COMMON_FIELDS}
    values.update(
        sport=fields["sport"] or "",
        sport_parent=fields["sport_parent"] or "",
        duration=dt.timedelta(seconds=fields["duration_s"] or 0),
        avg_speed_kmh=fields["avg_speed_kmh"],
        max_speed_kmh=fields["max_speed_kmh"],
        device=fields["device"] or "",
        name=fields["name"] or "",
        note=fields["note"] or "",
    )
    return values


def find_by_start(
    conn: sqlite3.Connection, user_id: int, started_at: dt.datetime, *, unlinked: bool = False
) -> TrainingSession | None:
    """The user's session starting at this instant; with `unlinked`, only among
    rows not yet linked to an AccessLink session."""
    where = "user_id = ? AND started_at BETWEEN ? AND ?"
    if unlinked:
        where += " AND accesslink_id IS NULL"
    found = sessions(conn, where, (user_id, started_at - START_TOLERANCE, started_at + START_TOLERANCE))
    return min(found, key=lambda s: s.id, default=None)


def attach_place(conn: sqlite3.Connection, session: TrainingSession, *, force: bool = False) -> bool:
    """Reverse-geocode the start point if needed. True when a place was set."""
    if not session.has_location or (session.place_id and not force):
        return False
    place = resolve_place(conn, session.latitude, session.longitude)
    if place is None:
        return False
    session.place_id = place.id
    save_session(conn, session, ["place_id"])
    return True
