from __future__ import annotations

import datetime as dt

import django_filters as filters
from django.db.models import Q, QuerySet

from .models import TrainingSession, sport_label, sport_label_expression


class SessionOrderingFilter(filters.OrderingFilter):
    """Sorts sport by its French label rather than Polar's English code."""

    def filter(self, queryset: QuerySet, value) -> QuerySet:
        if value and any(v.lstrip("-") == "sport" for v in value):
            queryset = queryset.annotate(sport_fr=sport_label_expression())
        return super().filter(queryset, value)


class TrainingSessionFilter(filters.FilterSet):
    """Filters backing the session list.

    Ranges come from sliders, so a slider parked at its low end must not filter
    at all -- otherwise sessions with no distance or elevation recorded (pool
    swims, indoor rides) would silently disappear. Minimums of zero are ignored,
    and maximums keep rows whose value is NULL.
    """

    # Required: the calendar shows one year at a time. Defaults to the latest.
    year = filters.ChoiceFilter(
        field_name="local_date", lookup_expr="year", label="Année", empty_label=None
    )
    # Set by the calendar: "2026-09" for a month, a Monday "2026-09-14" for a week.
    month = filters.CharFilter(method="filter_month")
    week = filters.CharFilter(method="filter_week")

    # Toggled by clicking the per-sport stats cards.
    sport = filters.MultipleChoiceFilter()

    duration_min = filters.NumberFilter(method="min_duration")
    duration_max = filters.NumberFilter(method="max_duration")
    distance_min = filters.NumberFilter(method="min_distance")
    distance_max = filters.NumberFilter(method="max_distance")
    ascent_min = filters.NumberFilter(method="min_ascent")
    ascent_max = filters.NumberFilter(method="max_ascent")

    # Set from the map viewport as "south,west,north,east".
    bbox = filters.CharFilter(method="filter_bbox")

    # Driven by the table's column headers: "distance", then "-distance", then none.
    order = SessionOrderingFilter(
        fields=(
            ("started_at", "date"),
            ("sport_fr", "sport"),
            ("duration", "duree"),
            ("distance_m", "distance"),
            ("avg_speed_kmh", "vitesse"),
            ("ascent_m", "denivele"),
            ("calories", "calories"),
            ("place__city", "ville"),
            ("place__departement", "departement"),
        ),
    )

    class Meta:
        model = TrainingSession
        fields: list[str] = []

    def __init__(self, data=None, *args, **kwargs):
        years = [
            d.year
            for d in TrainingSession.objects.dates("local_date", "year", order="DESC")
        ]
        if data is not None and years and data.get("year") not in {str(y) for y in years}:
            data = data.copy()
            data["year"] = str(years[0])
        super().__init__(data, *args, **kwargs)
        self.filters["year"].extra["choices"] = [(y, y) for y in years]
        sports = (
            TrainingSession.objects.order_by("sport")
            .values_list("sport", flat=True)
            .distinct()
        )
        self.filters["sport"].extra["choices"] = [
            (s, sport_label(s)) for s in sports if s
        ]

    @property
    def selected_year(self) -> int:
        return int(self.data.get("year") or dt.date.today().year)

    def filter_month(self, queryset: QuerySet, name: str, value) -> QuerySet:
        try:
            year, month = (int(part) for part in value.split("-"))
        except (AttributeError, ValueError):
            return queryset
        return queryset.filter(local_date__year=year, local_date__month=month)

    def filter_week(self, queryset: QuerySet, name: str, value) -> QuerySet:
        try:
            day = dt.date.fromisoformat(value)
        except (TypeError, ValueError):
            return queryset
        monday = day - dt.timedelta(days=day.weekday())
        return queryset.filter(
            local_date__range=(monday, monday + dt.timedelta(days=6))
        )

    # -- range helpers -------------------------------------------------------

    @staticmethod
    def _positive(value) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def min_duration(self, queryset: QuerySet, name: str, value) -> QuerySet:
        minutes = self._positive(value)
        if minutes is None:
            return queryset
        return queryset.filter(duration__gte=dt.timedelta(minutes=minutes))

    def max_duration(self, queryset: QuerySet, name: str, value) -> QuerySet:
        minutes = self._positive(value)
        if minutes is None:
            return queryset
        return queryset.filter(duration__lte=dt.timedelta(minutes=minutes))

    def min_distance(self, queryset: QuerySet, name: str, value) -> QuerySet:
        km = self._positive(value)
        if km is None:
            return queryset
        return queryset.filter(distance_m__gte=km * 1000)

    def max_distance(self, queryset: QuerySet, name: str, value) -> QuerySet:
        km = self._positive(value)
        if km is None:
            return queryset
        return queryset.filter(Q(distance_m__lte=km * 1000) | Q(distance_m__isnull=True))

    def min_ascent(self, queryset: QuerySet, name: str, value) -> QuerySet:
        metres = self._positive(value)
        if metres is None:
            return queryset
        return queryset.filter(ascent_m__gte=metres)

    def max_ascent(self, queryset: QuerySet, name: str, value) -> QuerySet:
        metres = self._positive(value)
        if metres is None:
            return queryset
        return queryset.filter(Q(ascent_m__lte=metres) | Q(ascent_m__isnull=True))

    def filter_bbox(self, queryset: QuerySet, name: str, value) -> QuerySet:
        """Restrict to sessions starting inside the visible map viewport."""
        try:
            south, west, north, east = (float(part) for part in value.split(","))
        except (AttributeError, ValueError):
            return queryset
        queryset = queryset.filter(latitude__gte=south, latitude__lte=north)
        if west <= east:
            return queryset.filter(longitude__gte=west, longitude__lte=east)
        # Viewport straddles the antimeridian.
        return queryset.filter(Q(longitude__gte=west) | Q(longitude__lte=east))
