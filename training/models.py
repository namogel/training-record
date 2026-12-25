from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass, fields

from .db import now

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

# Sports the explorer shows as one tile, with a smaller one for each inside.
# A sport can be in one group at most.
SPORT_GROUPS = [
    ["RUNNING", "TRAIL_RUNNING"],
]

# A triathlon's legs have sports of their own: the usual sport each stands for.
TRIATHLON_LEGS = {
    "TRIATHLON_SWIMMING": "SWIMMING",
    "TRIATHLON_CYCLING": "CYCLING",
    "TRIATHLON_RUNNING": "RUNNING",
}
# Shorter ones come from pressing the watch's button by mistake.
MIN_LEG_SECONDS = 60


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
    user_id: int  # whose session: every query goes through it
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
    legs: list[dict] | None = None  # a multisport session's exercises, see parse_session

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
    def triathlon_legs(self) -> list[dict]:
        """The legs under their usual sport, without the accidental ones; [] for other sports.

        `index` is the leg's place in `legs`.
        """
        if self.sport != "TRIATHLON":
            return []
        return [
            {**leg, "index": index, "sport": TRIATHLON_LEGS.get(leg["sport"], leg["sport"])}
            for index, leg in enumerate(self.legs or [])
            if (leg["duration_s"] or 0) >= MIN_LEG_SECONDS
        ]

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

# Columns the code writes; SQLite assigns the ids.
_SESSION_COLUMNS = tuple(f.name for f in fields(TrainingSession) if f.name != "id")
_PLACE_COLUMNS = tuple(f.name for f in fields(Place) if f.name != "id")


def _insert(table: str, columns: tuple[str, ...], extra: str = "") -> str:
    # Column names come from the dataclasses above, never from input.
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) {extra}"


def sessions(conn: sqlite3.Connection, where: str = "TRUE", params=()) -> list[TrainingSession]:
    """Sessions matching a SQL condition, newest first."""
    query = f"SELECT * FROM training_trainingsession WHERE {where} ORDER BY started_at DESC, id"
    return [TrainingSession(**row) for row in conn.execute(query, params)]


def save_session(
    conn: sqlite3.Connection, session: TrainingSession, only: list[str] | None = None
) -> None:
    """Insert a new session, or write the `only` fields (default all) of an existing one.

    local_date is always written, derived from the start and its offset.
    """
    session.local_date = session.started_local.date()
    session.updated_at = now()
    if session.id is None:
        session.created_at = session.updated_at
        values = [getattr(session, n) for n in _SESSION_COLUMNS]
        session.id = conn.execute(_insert("training_trainingsession", _SESSION_COLUMNS), values).lastrowid
        return
    names = [*dict.fromkeys([*(only or _SESSION_COLUMNS), "local_date", "updated_at"])]
    assignments = ", ".join(f"{n} = ?" for n in names)
    conn.execute(
        f"UPDATE training_trainingsession SET {assignments} WHERE id = ?",
        [*(getattr(session, n) for n in names), session.id],
    )


def place_at(conn: sqlite3.Connection, latitude: float, longitude: float) -> Place | None:
    """The cached place for already rounded coordinates."""
    row = conn.execute(
        "SELECT * FROM training_place WHERE latitude = ? AND longitude = ?", (latitude, longitude)
    ).fetchone()
    return Place(**row) if row else None


def add_place(conn: sqlite3.Connection, place: Place) -> Place:
    """Store a place, or return the one already cached at its coordinates."""
    place.created_at = now()
    conn.execute(
        _insert("training_place", _PLACE_COLUMNS, "ON CONFLICT (latitude, longitude) DO NOTHING"),
        [getattr(place, n) for n in _PLACE_COLUMNS],
    )
    return place_at(conn, place.latitude, place.longitude)
