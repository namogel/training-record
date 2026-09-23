from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, fields

import psycopg
from psycopg import sql
from psycopg.rows import class_row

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


def sport_label(value: str | None) -> str:
    """Polar's sport code as a French label, used by the explorer's data and the session model."""
    if not value:
        return ""
    return SPORT_LABELS_FR.get(value, value.replace("_", " ").capitalize())


@dataclass(kw_only=True)
class Place:
    """A reverse-geocoded location, shared by every session starting nearby."""

    id: int | None = None
    latitude: float
    longitude: float
    city: str = ""
    postcode: str = ""
    departement: str = ""
    departement_code: str = ""
    region: str = ""
    country_code: str = ""
    label: str = ""
    source: str = ""
    created_at: dt.datetime | None = None

    def __str__(self) -> str:
        return self.city or self.label or f"{self.latitude},{self.longitude}"

    @staticmethod
    def round_coords(latitude: float, longitude: float) -> tuple[float, float]:
        return round(latitude, COORD_PRECISION), round(longitude, COORD_PRECISION)


@dataclass(kw_only=True)
class TrainingSession:
    """One Polar training session, flattened from its summary.json."""

    id: int | None = None
    # Flow's training-session id: known only for sessions imported from Flow's web
    # app before the API sync existed; AccessLink does not expose it (and its
    # exercise id does not open the Flow page). The Polar Flow link is built from it.
    polar_id: str | None = None
    # AccessLink v4 identifiers; the sync's key once a session has been linked.
    # Mostly UUIDs, but older sessions come back with numeric ids, hence a string.
    accesslink_id: str | None = None
    exercise_id: str = ""

    # Authoritative instant, in UTC. Polar reports local wall-clock time plus an
    # offset; see polar/summary.py for why the raw feed cannot be trusted here.
    started_at: dt.datetime
    timezone_offset_minutes: int = 0
    # Calendar day where the session happened. Derived on save; stored so date
    # filters agree with the list for sessions recorded outside the Paris zone.
    local_date: dt.date | None = None

    sport: str
    sport_parent: str = ""

    duration: dt.timedelta
    distance_m: float | None = None
    avg_speed_kmh: float | None = None
    max_speed_kmh: float | None = None
    ascent_m: float | None = None
    descent_m: float | None = None
    calories: int | None = None
    hr_avg: int | None = None
    hr_max: int | None = None

    latitude: float | None = None
    longitude: float | None = None
    place_id: int | None = None

    device: str = ""
    name: str = ""
    note: str = ""

    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def __str__(self) -> str:
        return f"{self.started_local:%Y-%m-%d} {self.sport_display}"

    @property
    def started_local(self) -> dt.datetime:
        """Wall-clock time where the session happened, as a naive datetime.

        Naive on purpose: it is not an instant in any zone we know the rules of.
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


# --- Queries ---

# Columns the code writes; the database fills id, created_at and updated_at.
_SESSION_COLUMNS = tuple(
    f.name for f in fields(TrainingSession) if f.name not in ("id", "created_at", "updated_at")
)
_PLACE_COLUMNS = tuple(f.name for f in fields(Place) if f.name not in ("id", "created_at"))


def _assignments(names) -> sql.Composable:
    return sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(n)) for n in names)


def sessions(conn: psycopg.Connection, where: str = "TRUE", params=()) -> list[TrainingSession]:
    """Sessions matching a SQL condition, newest first."""
    query = f"SELECT * FROM training_trainingsession WHERE {where} ORDER BY started_at DESC, id"
    with conn.cursor(row_factory=class_row(TrainingSession)) as cur:
        return cur.execute(query, params).fetchall()


def save_session(
    conn: psycopg.Connection, session: TrainingSession, only: list[str] | None = None
) -> None:
    """Insert a new session, or write the `only` fields (default all) of an existing one.

    local_date is always written, derived from the start and its offset.
    """
    session.local_date = session.started_local.date()
    if session.id is None:
        query = sql.SQL(
            "INSERT INTO training_trainingsession ({}, created_at, updated_at) "
            "VALUES ({}, now(), now()) RETURNING id"
        ).format(
            sql.SQL(", ").join(map(sql.Identifier, _SESSION_COLUMNS)),
            sql.SQL(", ").join(sql.Placeholder() * len(_SESSION_COLUMNS)),
        )
        values = [getattr(session, n) for n in _SESSION_COLUMNS]
        session.id = conn.execute(query, values).fetchone()[0]
        return
    names = [*dict.fromkeys([*(only or _SESSION_COLUMNS), "local_date"])]
    query = sql.SQL(
        "UPDATE training_trainingsession SET {}, updated_at = now() WHERE id = %s"
    ).format(_assignments(names))
    conn.execute(query, [*(getattr(session, n) for n in names), session.id])


def place_at(conn: psycopg.Connection, latitude: float, longitude: float) -> Place | None:
    """The cached place for already rounded coordinates."""
    with conn.cursor(row_factory=class_row(Place)) as cur:
        return cur.execute(
            "SELECT * FROM training_place WHERE latitude = %s AND longitude = %s",
            (latitude, longitude),
        ).fetchone()


def add_place(conn: psycopg.Connection, place: Place) -> Place:
    """Store a place, or return the one already cached at its coordinates."""
    query = sql.SQL(
        "INSERT INTO training_place ({}, created_at) VALUES ({}, now()) "
        "ON CONFLICT (latitude, longitude) DO NOTHING"
    ).format(
        sql.SQL(", ").join(map(sql.Identifier, _PLACE_COLUMNS)),
        sql.SQL(", ").join(sql.Placeholder() * len(_PLACE_COLUMNS)),
    )
    conn.execute(query, [getattr(place, n) for n in _PLACE_COLUMNS])
    return place_at(conn, place.latitude, place.longitude)
