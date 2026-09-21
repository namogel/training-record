"""Flatten a Polar session summary into the fields the app stores.

The summary endpoint carries everything the session list needs, so the multi-MB
TCX/GPX exports are only required if we ever draw the actual route.

Timezones: `startDate` is naive *local* wall-clock time and `timezoneOffset` is
the local offset in minutes east of UTC. The calendar endpoint reports the same
naive value with a "Z" suffix, which is wrong -- taking it at face value shifts
every session by the offset. Verified against a session whose summary said
09:44:59 +120 and whose TCX (true UTC) said 07:44:59Z.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Mapping

_ISO_DURATION = re.compile(
    r"^P(?:(?P<days>[\d.]+)D)?"
    r"(?:T(?:(?P<hours>[\d.]+)H)?(?:(?P<minutes>[\d.]+)M)?(?:(?P<seconds>[\d.]+)S)?)?$"
)
_SECONDS_PER = {"days": 86400.0, "hours": 3600.0, "minutes": 60.0, "seconds": 1.0}


def parse_iso_duration(value: Any) -> float | None:
    """ISO-8601 duration ("PT2H10M55.001S") to seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = _ISO_DURATION.match(value.strip())
    if not match:
        return None
    parts = {k: v for k, v in match.groupdict().items() if v is not None}
    if not parts:
        return None
    return sum(float(v) * _SECONDS_PER[k] for k, v in parts.items())


def _naive(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.strip().rstrip("Z")).replace(tzinfo=None)
    except ValueError:
        return None


def _exercise_list(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    exercises = payload.get("exercises")
    if isinstance(exercises, dict):
        return [e for e in exercises.values() if isinstance(e, dict)]
    if isinstance(exercises, list):
        return [e for e in exercises if isinstance(e, dict)]
    return []


def _sum_over(exercises: list[dict[str, Any]], key: str) -> float | None:
    values = [e[key] for e in exercises if isinstance(e.get(key), (int, float))]
    return float(sum(values)) if values else None


def _statistic(exercise: dict[str, Any], metric: str, field: str) -> float | None:
    stats = exercise.get("trainingStatistic")
    if not isinstance(stats, dict):
        return None
    entry = stats.get(metric)
    if not isinstance(entry, dict):
        return None
    value = entry.get(field)
    return float(value) if isinstance(value, (int, float)) else None


def parse_summary(
    payload: Mapping[str, Any], sports: Mapping[int, str] | None = None
) -> dict[str, Any]:
    """Flatten one `/api/training/analysis/{id}/summary` response."""
    exercises = _exercise_list(payload)
    first = exercises[0] if exercises else {}

    started_local = _naive(payload.get("startDate")) or _naive(first.get("startTime"))
    offset_minutes = payload.get("timezoneOffset")
    if not isinstance(offset_minutes, int):
        offset_minutes = first.get("timezoneOffset")
    offset_minutes = offset_minutes if isinstance(offset_minutes, int) else 0

    started_utc = None
    if started_local is not None:
        started_utc = (started_local - dt.timedelta(minutes=offset_minutes)).replace(
            tzinfo=dt.UTC
        )

    duration_s = parse_iso_duration(payload.get("duration")) or parse_iso_duration(
        first.get("duration")
    )
    distance_m = payload.get("distance")
    distance_m = float(distance_m) if isinstance(distance_m, (int, float)) else None

    sport_id = (first.get("sport") or {}).get("id") if isinstance(first.get("sport"), dict) else None
    sport = (sports or {}).get(sport_id) if sport_id is not None else None
    sport = sport or first.get("sportParent")

    avg_speed = _statistic(first, "SPEED", "avg")
    if avg_speed is None and distance_m and duration_s:
        avg_speed = distance_m / duration_s * 3.6

    return {
        "polar_id": str(payload.get("id", "")),
        "started_at": started_utc,
        "started_local": started_local,
        "timezone_offset_minutes": offset_minutes,
        "sport": sport,
        "sport_id": sport_id,
        "sport_parent": first.get("sportParent"),
        "duration_s": duration_s,
        "distance_m": distance_m,
        "calories": payload.get("kiloCalories"),
        "ascent_m": _sum_over(exercises, "ascent"),
        "descent_m": _sum_over(exercises, "descent"),
        "avg_speed_kmh": avg_speed,
        "max_speed_kmh": _statistic(first, "SPEED", "max"),
        "hr_avg": payload.get("hrAverage"),
        "hr_max": payload.get("hrMax"),
        "latitude": payload.get("latitude") if isinstance(payload.get("latitude"), (int, float)) else None,
        "longitude": payload.get("longitude") if isinstance(payload.get("longitude"), (int, float)) else None,
        "device": payload.get("deviceName") or None,
        "note": payload.get("note") or None,
        "name": payload.get("trainingSessionName") or None,
    }
