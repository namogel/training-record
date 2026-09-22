from __future__ import annotations

import datetime as dt

from django.db import models

# Cache granularity for reverse geocoding. 3 decimals is ~110 m, so repeated
# starts from the same trailhead or front door collapse onto one lookup.
COORD_PRECISION = 3


# Polar names sports in English SCREAMING_SNAKE. Anything missing here falls
# back to a prettified version of the raw name rather than breaking the page.
SPORT_LABELS_FR = {
    "TRIATHLON": "Triathlon",
    "FREE_MULTISPORT": "Multisport",
    "RUNNING": "Course à pied",
    "JOGGING": "Jogging",
    "TRAIL_RUNNING": "Trail",
    "WALKING": "Marche",
    "NORDIC_WALKING": "Marche nordique",
    "HIKING": "Randonnée",
    "CYCLING": "Vélo",
    "INDOOR_CYCLING": "Vélo d'intérieur",
    "MOUNTAIN_BIKING": "VTT",
    "SWIMMING": "Natation",
    "OPEN_WATER_SWIMMING": "Nage en eau libre",
    "ROWING": "Aviron",
    "WATERSPORTS_KAYAKING": "Kayak",
    "SNOWBOARDING": "Snowboard",
    "DOWNHILL_SKIING": "Ski alpin",
    "CROSS-COUNTRY_SKIING": "Ski de fond",
    "SKATING": "Patinage",
    "STRENGTH_TRAINING": "Musculation",
    "CORE": "Gainage",
    "TENNIS": "Tennis",
    "OTHER_INDOOR": "Autre (intérieur)",
    "OTHER_OUTDOOR": "Autre (extérieur)",
}


def sport_label_expression() -> models.Case:
    """sport_label() as SQL, so the database can sort by the French name."""
    return models.Case(
        *(models.When(sport=code, then=models.Value(label)) for code, label in SPORT_LABELS_FR.items()),
        default=models.F("sport"),
        output_field=models.CharField(),
    )


def sport_label(value: str | None) -> str:
    """Polar's sport code as a French label, shared by the filters and the list."""
    if not value:
        return ""
    return SPORT_LABELS_FR.get(value, value.replace("_", " ").capitalize())


class Place(models.Model):
    """A reverse-geocoded location, shared by every session starting nearby."""

    latitude = models.FloatField()
    longitude = models.FloatField()
    city = models.CharField(max_length=120, blank=True, db_index=True)
    postcode = models.CharField(max_length=16, blank=True)
    departement = models.CharField(max_length=80, blank=True, db_index=True)
    departement_code = models.CharField(max_length=8, blank=True)
    region = models.CharField(max_length=100, blank=True)
    country_code = models.CharField(max_length=2, blank=True)
    label = models.CharField(max_length=255, blank=True)
    source = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["latitude", "longitude"], name="unique_place_coords"
            )
        ]
        ordering = ["departement", "city"]

    def __str__(self) -> str:
        return self.city or self.label or f"{self.latitude},{self.longitude}"

    @staticmethod
    def round_coords(latitude: float, longitude: float) -> tuple[float, float]:
        return round(latitude, COORD_PRECISION), round(longitude, COORD_PRECISION)


class TrainingSession(models.Model):
    """One Polar training session, flattened from its summary.json."""

    # Flow's training-session id: known only for sessions imported from Flow's web
    # app before the API sync existed; AccessLink does not expose it (and its
    # exercise id does not open the Flow page). The Polar Flow link is built from it.
    polar_id = models.CharField(max_length=32, unique=True, null=True, blank=True)
    # AccessLink v4 identifiers; the sync's key once a session has been linked.
    # Mostly UUIDs, but older sessions come back with numeric ids, hence a string.
    accesslink_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    exercise_id = models.CharField(max_length=32, blank=True)

    # Authoritative instant, in UTC. Polar reports local wall-clock time plus an
    # offset; see polar/summary.py for why the raw feed cannot be trusted here.
    started_at = models.DateTimeField(db_index=True)
    timezone_offset_minutes = models.IntegerField(default=0)
    # Calendar day where the session happened. Derived in save(); stored so date
    # filters agree with the list for sessions recorded outside the Paris zone.
    local_date = models.DateField(db_index=True)

    sport = models.CharField(max_length=64, db_index=True)
    sport_parent = models.CharField(max_length=64, blank=True)

    duration = models.DurationField()
    distance_m = models.FloatField(null=True, blank=True)
    avg_speed_kmh = models.FloatField(null=True, blank=True)
    max_speed_kmh = models.FloatField(null=True, blank=True)
    ascent_m = models.FloatField(null=True, blank=True)
    descent_m = models.FloatField(null=True, blank=True)
    calories = models.IntegerField(null=True, blank=True)
    hr_avg = models.IntegerField(null=True, blank=True)
    hr_max = models.IntegerField(null=True, blank=True)

    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    place = models.ForeignKey(
        Place, null=True, blank=True, on_delete=models.SET_NULL, related_name="sessions"
    )

    device = models.CharField(max_length=80, blank=True)
    name = models.CharField(max_length=200, blank=True)
    note = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["sport", "-started_at"])]

    def __str__(self) -> str:
        return f"{self.started_local:%Y-%m-%d} {self.sport_display}"

    def save(self, *args, **kwargs):
        self.local_date = self.started_local.date()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and {"started_at", "timezone_offset_minutes"} & set(
            update_fields
        ):
            kwargs["update_fields"] = {*update_fields, "local_date"}
        super().save(*args, **kwargs)

    @property
    def started_local(self) -> dt.datetime:
        """Wall-clock time where the session happened, as a naive datetime.

        Naive on purpose: an aware value would be converted again to the project
        timezone on render, shifting sessions recorded in other zones.
        """
        return (
            self.started_at + dt.timedelta(minutes=self.timezone_offset_minutes)
        ).replace(tzinfo=None)

    @property
    def sport_display(self) -> str:
        return sport_label(self.sport)

    @property
    def distance_km(self) -> float | None:
        return self.distance_m / 1000 if self.distance_m is not None else None

    @property
    def polar_url(self) -> str | None:
        """The session's page in the Polar Flow web app, when its Flow id is known."""
        if not self.polar_id:
            return None
        return f"https://flow.polar.com/training/analysis/{self.polar_id}"

    @property
    def uses_pace(self) -> bool:
        """Running is measured in min/km, everything else in km/h.

        Polar's own sport_parent groups RUNNING and TRAIL_RUNNING (and would
        group JOGGING), so this needs no list of sport names to maintain.
        """
        return (self.sport_parent or "").upper() == "RUNNING"

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None
