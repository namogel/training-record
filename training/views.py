from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict

from django.db.models import Count, Max, Sum
from django.shortcuts import render

from .filters import TrainingSessionFilter
from .models import TrainingSession, sport_label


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


def _by_sport(queryset, selected: list[str]) -> list[dict]:
    """Stats cards, which double as the sport filter.

    A selected sport keeps its card even at zero sessions, otherwise it could
    not be unticked once other filters had emptied it.
    """
    rows = list(
        queryset.values("sport")
        .annotate(
            count=Count("id"),
            distance=Sum("distance_m"),
            ascent=Sum("ascent_m"),
            duration=Sum("duration"),
        )
        .order_by("-count")
    )
    present = {row["sport"] for row in rows}
    rows += [
        {"sport": s, "count": 0, "distance": None, "ascent": None, "duration": None}
        for s in selected
        if s not in present
    ]
    return [
        {**row, "label": sport_label(row["sport"]), "selected": row["sport"] in selected}
        for row in rows
    ]


def _map_points(queryset) -> list[dict]:
    """One marker per city, sized by how many sessions started there."""
    rows = (
        queryset.filter(place__isnull=False)
        .values(
            "place__id",
            "place__city",
            "place__departement",
            "place__latitude",
            "place__longitude",
        )
        .annotate(count=Count("id"), distance=Sum("distance_m"))
        .order_by("-count")
    )
    return [
        {
            "id": row["place__id"],
            "city": row["place__city"],
            "departement": row["place__departement"],
            "lat": row["place__latitude"],
            "lon": row["place__longitude"],
            "count": row["count"],
            "km": round((row["distance"] or 0) / 1000, 1),
        }
        for row in rows
    ]


def _filterset(request, drop: tuple[str, ...] = ()) -> TrainingSessionFilter:
    """The request's filters, optionally ignoring some of them.

    QueryDict.copy() rather than a dict: repeated keys such as several ticked
    sports must all survive.
    """
    data = request.GET.copy()
    for key in drop:
        data.pop(key, None)
    return TrainingSessionFilter(
        data, queryset=TrainingSession.objects.select_related("place")
    )


def _calendar(request, year: int) -> dict:
    """Sessions per day for the calendar dots.

    Honours every filter except the month/week picked in the calendar itself,
    otherwise choosing a week would wipe the dots from every other day.
    """
    days: dict[str, list[str]] = defaultdict(list)
    rows = (
        _filterset(request, drop=("month", "week"))
        .qs.order_by("started_at")
        .values_list("local_date", "sport")
    )
    for day, sport in rows:
        days[day.isoformat()].append(sport_label(sport))
    return {"year": year, "today": dt.date.today().isoformat(), "days": days}


def session_list(request):
    session_filter = _filterset(request)
    sessions = session_filter.qs
    selected_sports = session_filter.form.cleaned_data.get("sport") or []
    # Cards cover every sport the other filters allow, selected or not.
    sport_facet = _filterset(request, drop=("sport",)).qs

    # The map viewport can only ever match sessions that have coordinates, so
    # say how many were set aside rather than letting them vanish silently.
    hidden_without_gps = 0
    if request.GET.get("bbox"):
        hidden_without_gps = (
            _filterset(request, drop=("bbox",)).qs.filter(latitude__isnull=True).count()
        )

    context = {
        "filter": session_filter,
        "sessions": sessions,
        "points": _map_points(sessions),
        "by_sport": _by_sport(sport_facet, selected_sports),
        "selected_sports": selected_sports,
        "totals": sport_facet.aggregate(
            count=Count("id"),
            distance=Sum("distance_m"),
            ascent=Sum("ascent_m"),
            duration=Sum("duration"),
        ),
        "bounds": slider_bounds(),
        "calendar": _calendar(request, session_filter.selected_year),
        "hidden_without_gps": hidden_without_gps,
    }
    # HTMX asks for just the results pane; a normal request gets the whole page.
    template = (
        "training/_results.html" if request.htmx else "training/session_list.html"
    )
    return render(request, template, context)
