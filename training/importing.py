"""Helpers for turning parsed Polar sessions into TrainingSession rows.

Sessions imported before the API sync carry Flow ids but no AccessLink ids, so
the sync links them on their start instant, which both sources agree on to the second.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from .geocode import resolve_place
from .models import TrainingSession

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


def find_by_start(started_at: dt.datetime, **unlinked) -> TrainingSession | None:
    """The session starting at this instant, optionally only among rows lacking an id.

    e.g. find_by_start(t, accesslink_id__isnull=True)
    """
    return (
        TrainingSession.objects.filter(
            started_at__range=(started_at - START_TOLERANCE, started_at + START_TOLERANCE),
            **unlinked,
        )
        .order_by("pk")
        .first()
    )


def attach_place(session: TrainingSession, *, force: bool = False) -> bool:
    """Reverse-geocode the start point if needed. True when a place was set."""
    if not session.has_location or (session.place_id and not force):
        return False
    place = resolve_place(session.latitude, session.longitude)
    if place is None:
        return False
    session.place = place
    session.save(update_fields=["place"])
    return True
