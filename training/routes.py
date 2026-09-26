"""A session's GPS track, for the map.

AccessLink only gives routes through the session list with features=routes,
which then accepts one day per request. A track is fetched the first time it
is asked for and kept in training_route, thinned to what a map line needs:
Polar records about a point a second.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from typing import Any

from polar.accesslink import AccessLinkClient, AccessLinkError, _extract_sessions

from .db import now
from .models import TrainingSession
from .polar_token import DbTokenStore

MIN_STEP_M = 4  # points closer than this to the previous one kept are dropped
DIGITS = 5  # about a metre


class RouteNotFound(AccessLinkError):
    """Polar does not have this session (any more)."""


Segments = list[list[list[float]]]


def session_route(conn: sqlite3.Connection, session: TrainingSession) -> Segments:
    """The session's track, from the cache or else from Polar. Raises AccessLinkError."""
    row = conn.execute("SELECT segments FROM training_route WHERE session_id = ?", (session.id,)).fetchone()
    if row:
        return json.loads(row["segments"])
    segments = _fetch(session)
    conn.execute(
        "INSERT OR REPLACE INTO training_route (session_id, segments, fetched_at) VALUES (?, ?, ?)",
        (session.id, json.dumps(segments, separators=(",", ":")), now()),
    )
    return segments


def _fetch(session: TrainingSession) -> Segments:
    if not session.accesslink_id:
        raise RouteNotFound(f"{session} is not linked to an AccessLink session")
    day = session.started_local.date()
    payload = AccessLinkClient(DbTokenStore(session.user_id)).get(
        "/training-sessions/list",
        **{
            "from": f"{day.isoformat()}T00:00:00",
            "to": f"{(day + dt.timedelta(days=1)).isoformat()}T00:00:00",
            "features": ["routes"],
        },
    )
    for found in _extract_sessions(payload):
        if str(found["identifier"]["id"]) == session.accesslink_id:
            return segments_of(found)
    raise RouteNotFound(f"Polar has no session {session.accesslink_id} on {day}")


def segments_of(payload: dict[str, Any]) -> Segments:
    """One thinned line per exercise that has GPS points."""
    segments = []
    for exercise in payload.get("exercises") or []:
        waypoints = ((exercise.get("routes") or {}).get("route") or {}).get("wayPoints") or []
        line: list[list[float]] = []
        for point in waypoints:
            lat, lon = point.get("latitude"), point.get("longitude")
            if lat is None or lon is None or (lat == 0 and lon == 0):  # no fix yet
                continue
            if line and _distance_m(line[-1], (lat, lon)) < MIN_STEP_M:
                continue
            line.append([round(lat, DIGITS), round(lon, DIGITS)])
        if len(line) > 1:
            segments.append(line)
    return segments


def _distance_m(a, b) -> float:
    """Equirectangular approximation: exact enough over a few metres."""
    lat = math.radians((a[0] + b[0]) / 2)
    dx = math.radians(b[1] - a[1]) * math.cos(lat)
    dy = math.radians(b[0] - a[0])
    return 6_371_000 * math.hypot(dx, dy)
