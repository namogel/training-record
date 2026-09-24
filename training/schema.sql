-- The whole schema: python -m training.db init
-- Safe to run again on an existing database, which then only gains what it lacks.
--
-- Declared types timestamp, date, duration and boolean are converted by
-- training/db.py: timestamps are UTC text (2026-09-24T07:30:00.000000Z),
-- durations seconds, booleans 0/1. The code sets every timestamp itself, so
-- there are no SQL-side defaults to disagree with that format.

CREATE TABLE IF NOT EXISTS training_place (
    id INTEGER PRIMARY KEY,
    -- Rounded to models.COORD_PRECISION: the geocoding cache key.
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    city TEXT NOT NULL DEFAULT '',
    postcode TEXT NOT NULL DEFAULT '',
    departement TEXT NOT NULL DEFAULT '',
    departement_code TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    country_code TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    created_at timestamp NOT NULL,
    CONSTRAINT unique_place_coords UNIQUE (latitude, longitude)
);
CREATE INDEX IF NOT EXISTS training_place_city ON training_place (city);
CREATE INDEX IF NOT EXISTS training_place_departement ON training_place (departement);

CREATE TABLE IF NOT EXISTS training_trainingsession (
    id INTEGER PRIMARY KEY,
    polar_id TEXT UNIQUE,
    accesslink_id TEXT UNIQUE,
    exercise_id TEXT NOT NULL DEFAULT '',

    started_at timestamp NOT NULL,
    timezone_offset_minutes INTEGER NOT NULL DEFAULT 0,
    local_date date NOT NULL,

    sport TEXT NOT NULL,
    sport_parent TEXT NOT NULL DEFAULT '',

    duration duration NOT NULL,
    distance_m REAL,
    avg_speed_kmh REAL,
    max_speed_kmh REAL,
    ascent_m REAL,
    descent_m REAL,
    calories INTEGER,
    hr_avg INTEGER,
    hr_max INTEGER,

    latitude REAL,
    longitude REAL,
    place_id INTEGER REFERENCES training_place (id) ON DELETE SET NULL,

    device TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',

    created_at timestamp NOT NULL,
    updated_at timestamp NOT NULL
);
CREATE INDEX IF NOT EXISTS training_session_started_at ON training_trainingsession (started_at);
CREATE INDEX IF NOT EXISTS training_session_local_date ON training_trainingsession (local_date);
CREATE INDEX IF NOT EXISTS training_session_sport ON training_trainingsession (sport, started_at DESC);
CREATE INDEX IF NOT EXISTS training_session_place ON training_trainingsession (place_id);

-- The AccessLink token response as JSON: one row, rewritten at each refresh.
CREATE TABLE IF NOT EXISTS polar_token (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    token TEXT NOT NULL,
    updated_at timestamp NOT NULL
);

-- --- Login ---

CREATE TABLE IF NOT EXISTS app_user (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,  -- stored lowercased
    password_hash TEXT NOT NULL,    -- Argon2id, in its PHC string form
    created_at timestamp NOT NULL
);

-- Every login attempt, kept for auth.HISTORY; the throttle counts the recent
-- failures. `username` is what was typed, whether or not such a user exists.
CREATE TABLE IF NOT EXISTS login_attempt (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    ip TEXT NOT NULL,
    attempted_at timestamp NOT NULL,
    succeeded boolean NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS login_attempt_ip ON login_attempt (ip, attempted_at);
CREATE INDEX IF NOT EXISTS login_attempt_username ON login_attempt (username, attempted_at);
