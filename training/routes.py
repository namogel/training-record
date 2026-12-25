"""The sessions' GPS tracks, for the maps.

AccessLink only gives routes through the session list with features=routes,
which then accepts one day per request. The sync fetches the tracks of the
sessions it brings in (fetch_missing_routes) and keeps them in training_route,
thinned to what a map line needs: Polar records about a point a second. One
still missing when its session is opened is fetched then (session_route).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from itertools import combinations, pairwise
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
    _store_route(conn, session.id, segments)
    return segments


def _store_route(conn: sqlite3.Connection, session_id: int, segments: Segments) -> dt.datetime:
    """Keep the session's track; returns when it was fetched, now."""
    fetched_at = now()
    conn.execute(
        "INSERT OR REPLACE INTO training_route (session_id, segments, fetched_at) VALUES (?, ?, ?)",
        (session_id, json.dumps(segments, separators=(",", ":")), fetched_at),
    )
    return fetched_at


def _fetch(session: TrainingSession) -> Segments:
    if not session.accesslink_id:
        raise RouteNotFound(f"{session} is not linked to an AccessLink session")
    day = session.started_local.date()
    for found in _with_routes(AccessLinkClient(DbTokenStore(session.user_id)), day):
        if str(found["identifier"]["id"]) == session.accesslink_id:
            return segments_of(found)
    raise RouteNotFound(f"Polar has no session {session.accesslink_id} on {day}")


def _with_routes(client: AccessLinkClient, day: dt.date) -> list[dict[str, Any]]:
    """The day's sessions as Polar gives them, with their tracks."""
    return _extract_sessions(client.get(
        "/training-sessions/list",
        **{
            "from": f"{day.isoformat()}T00:00:00",
            "to": f"{(day + dt.timedelta(days=1)).isoformat()}T00:00:00",
            "features": ["routes"],
        },
    ))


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


def leg_route(session: TrainingSession, segments: Segments, index: int) -> Segments:
    """The part of a multisport session's track that is its leg `index`; [] without GPS.

    A leg without GPS has no line, so there can be fewer lines than legs: they
    are paired in order, whichever way brings their lengths closest.
    """
    distances = [leg["distance_m"] or 0 for leg in session.legs or []]
    lengths = [sum(_distance_m(a, b) for a, b in pairwise(line)) for line in segments]
    if len(lengths) > len(distances):
        return []
    owners = min(
        combinations(range(len(distances)), len(lengths)),
        key=lambda legs: sum(abs(distances[leg] - length) for leg, length in zip(legs, lengths)),
    )
    return [line for leg, line in zip(owners, segments) if leg == index]


def _distance_m(a, b) -> float:
    """Equirectangular approximation: exact enough over a few metres."""
    lat = math.radians((a[0] + b[0]) / 2)
    dx = math.radians(b[1] - a[1]) * math.cos(lat)
    dy = math.radians(b[0] - a[0])
    return 6_371_000 * math.hypot(dx, dy)


# --- The heatmap: every route at once ---

HEATMAP_TOLERANCE_M = 4  # a heatmap line may stray this far from the recorded track


def heatmap_routes(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    """Every stored route of the user's, simplified and encoded for the heatmap."""
    rows = conn.execute(
        "SELECT r.session_id, r.fetched_at, h.lines, h.fetched_at AS built_from, s.sport, s.local_date"
        " FROM training_route r JOIN training_trainingsession s ON s.id = r.session_id"
        " LEFT JOIN training_route_heatmap h ON h.session_id = r.session_id"
        " WHERE s.user_id = ? ORDER BY s.started_at",
        (user_id,),
    ).fetchall()
    routes = []
    for row in rows:
        if row["lines"] is not None and row["built_from"] == row["fetched_at"]:
            lines = json.loads(row["lines"])
        else:  # never built, or the route was fetched again since
            (segments,) = conn.execute(
                "SELECT segments FROM training_route WHERE session_id = ?", (row["session_id"],)
            ).fetchone()
            lines = _store_heatmap_lines(conn, row["session_id"], row["fetched_at"], json.loads(segments))
        if lines:
            routes.append({
                "id": row["session_id"], "sport": row["sport"], "date": row["local_date"].isoformat(), "lines": lines,
            })
    return routes


def _store_heatmap_lines(
    conn: sqlite3.Connection, session_id: int, fetched_at: dt.datetime, segments: Segments
) -> list[str]:
    """Simplify a route for the heatmap and keep the result: simplifying the
    whole history takes seconds, and a route only changes when fetched again."""
    lines = [encode_polyline(simplify(line, HEATMAP_TOLERANCE_M)) for line in segments]
    conn.execute(
        "INSERT OR REPLACE INTO training_route_heatmap (session_id, lines, fetched_at) VALUES (?, ?, ?)",
        (session_id, json.dumps(lines, separators=(",", ":")), fetched_at),
    )
    return lines


def fetch_missing_routes(
    conn: sqlite3.Connection, user_id: int, client: AccessLinkClient, max_days: int | None = None
) -> int:
    """Fetch from Polar the routes the user's GPS sessions do not have yet,
    ready for the heatmap; returns how many.

    A request per day, for the `max_days` most recent days concerned, or all of
    them. A session Polar does not return stays without a route, and is asked
    for again next time.
    """
    wanted: dict[dt.date, dict[str, int]] = {}
    for row in conn.execute(
        "SELECT id, accesslink_id, local_date FROM training_trainingsession s"
        " WHERE user_id = ? AND latitude IS NOT NULL AND accesslink_id IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM training_route r WHERE r.session_id = s.id)"
        " ORDER BY local_date DESC",
        (user_id,),
    ).fetchall():
        wanted.setdefault(row["local_date"], {})[row["accesslink_id"]] = row["id"]
    fetched = 0
    for day in list(wanted)[:max_days]:
        for found in _with_routes(client, day):
            session_id = wanted[day].get(str(found["identifier"]["id"]))
            if session_id is None:
                continue
            segments = segments_of(found)
            _store_heatmap_lines(conn, session_id, _store_route(conn, session_id, segments), segments)
            fetched += 1
    return fetched


def simplify(line: list[list[float]], tolerance_m: float) -> list[list[float]]:
    """Douglas–Peucker, in metres on a local flat projection."""
    if len(line) < 3:
        return line
    lat0 = math.radians(line[0][0])
    scale_x = 6_371_000 * math.cos(lat0) * math.pi / 180
    scale_y = 6_371_000 * math.pi / 180
    pts = [(lon * scale_x, lat * scale_y) for lat, lon in line]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    tol2 = tolerance_m * tolerance_m
    while stack:
        first, last = stack.pop()
        ax, ay = pts[first]
        bx, by = pts[last]
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        worst, worst_d2 = -1, tol2
        for i in range(first + 1, last):
            px, py = pts[i]
            if length2:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
                ex, ey = ax + t * dx - px, ay + t * dy - py
            else:
                ex, ey = px - ax, py - ay
            d2 = ex * ex + ey * ey
            if d2 > worst_d2:
                worst, worst_d2 = i, d2
        if worst > 0:
            keep[worst] = True
            stack.append((first, worst))
            stack.append((worst, last))
    return [point for point, kept in zip(line, keep) if kept]


def encode_polyline(line: list[list[float]]) -> str:
    """Google's encoded polyline format, precision 5: a few bytes a point."""
    out = []
    prev_lat = prev_lon = 0
    for lat, lon in line:
        ilat, ilon = round(lat * 1e5), round(lon * 1e5)
        for delta in (ilat - prev_lat, ilon - prev_lon):
            value = ~(delta << 1) if delta < 0 else delta << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        prev_lat, prev_lon = ilat, ilon
    return "".join(out)
