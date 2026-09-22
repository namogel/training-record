from __future__ import annotations

import datetime as dt
import math

from django.db.models import Max
from django.http import JsonResponse
from django.shortcuts import render

from .models import Place, TrainingSession, sport_label


def _round_up(value: float, step: int) -> int:
    return int(math.ceil((value or 0) / step) * step) or step


def slider_bounds() -> dict[str, int]:
    """Upper ends of the range sliders, from the whole dataset so they stay put."""
    limits = TrainingSession.objects.aggregate(
        duration=Max("duration"), distance=Max("distance_m"), ascent=Max("ascent_m")
    )
    duration = limits["duration"].total_seconds() / 60 if limits["duration"] else 0
    return {
        "duration": _round_up(duration, 30),
        "distance": _round_up((limits["distance"] or 0) / 1000, 10),
        "ascent": _round_up(limits["ascent"] or 0, 100),
    }


def session_list(request):
    """The explorer page; its data comes from session_data."""
    return render(request, "training/session_list.html")


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _session_row(session: TrainingSession) -> dict:
    """One session, flattened for the browser, which does all the filtering.

    Raw values only; the page formats them, since it also sorts on them.
    """
    started = session.started_local
    return {
        "id": session.id,
        "ts": int(session.started_at.timestamp()),
        "date": session.local_date.isoformat(),
        "time": f"{started:%H:%M}",
        "sport": session.sport,
        "pace": session.uses_pace,
        "duration": round(session.duration.total_seconds(), 1),
        "distance": _round(session.distance_m, 2),
        "speed": _round(session.avg_speed_kmh, 3),
        "ascent": _round(session.ascent_m, 2),
        "calories": session.calories,
        "lat": _round(session.latitude, 5),
        "lon": _round(session.longitude, 5),
        "place": session.place_id,
        "polar_url": session.polar_url,
    }


def session_data(request):
    """Every session plus the lookups the explorer needs, in one response.

    Sessions point at their place by id rather than repeating its name. Under
    100 KB gzipped for the whole history, so the page loads it once and
    filters locally instead of asking the server on every change.
    """
    sessions = TrainingSession.objects.order_by("-started_at")
    places = Place.objects.filter(sessions__isnull=False).distinct()
    sports = TrainingSession.objects.order_by().values_list("sport", flat=True).distinct()
    return JsonResponse(
        {
            "sessions": [_session_row(s) for s in sessions],
            "places": {
                p.id: {
                    "city": p.city,
                    "departement": p.departement,
                    "lat": p.latitude,
                    "lon": p.longitude,
                }
                for p in places
            },
            "sports": {code: sport_label(code) for code in sports if code},
            "bounds": slider_bounds(),
            "today": dt.date.today().isoformat(),
        },
        json_dumps_params={"ensure_ascii": False},
    )
