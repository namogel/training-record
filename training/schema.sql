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
    -- NOT NULL in effect: the code always sets it. Declared nullable because
    -- databases from before there were several users gained it by ALTER TABLE.
    user_id INTEGER REFERENCES app_user (id) ON DELETE CASCADE,
    -- Globally unique: a Polar account links to one user only (polar_account).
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
    -- A multisport session's exercises in order, as polar.accesslink.parse_session
    -- gives them; NULL for a single sport, or if not synced since this was added.
    legs json,

    created_at timestamp NOT NULL,
    updated_at timestamp NOT NULL
);
CREATE INDEX IF NOT EXISTS training_session_user ON training_trainingsession (user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS training_session_started_at ON training_trainingsession (started_at);
CREATE INDEX IF NOT EXISTS training_session_local_date ON training_trainingsession (local_date);
CREATE INDEX IF NOT EXISTS training_session_sport ON training_trainingsession (sport, started_at DESC);
CREATE INDEX IF NOT EXISTS training_session_place ON training_trainingsession (place_id);

-- Each user's link to Polar AccessLink. No row: the user has not connected
-- Polar yet, and the app only shows them how to.
CREATE TABLE IF NOT EXISTS polar_account (
    user_id INTEGER PRIMARY KEY REFERENCES app_user (id) ON DELETE CASCADE,
    -- The token's subject: the same Polar account cannot be linked twice.
    polar_user_id TEXT NOT NULL UNIQUE,
    token TEXT NOT NULL,  -- the token response as JSON, rewritten at each refresh
    -- The history import goes backwards from the day Polar was connected, a
    -- chunk at a time: every session from this day on is in. NULL once the
    -- whole history is, which is when the user gets to the explorer.
    imported_from date,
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

-- Accounts created on the signup page, for the per-IP limit (auth.SIGNUP_WINDOW).
CREATE TABLE IF NOT EXISTS signup (
    id INTEGER PRIMARY KEY,
    ip TEXT NOT NULL,
    signed_up_at timestamp NOT NULL
);
CREATE INDEX IF NOT EXISTS signup_ip ON signup (ip, signed_up_at);

-- GPS tracks, fetched from Polar the first time the page shows a session's
-- route (training/routes.py), then served from here.
CREATE TABLE IF NOT EXISTS training_route (
    session_id INTEGER PRIMARY KEY REFERENCES training_trainingsession (id) ON DELETE CASCADE,
    -- JSON: one [[lat, lon], ...] line per exercise, so a multisport session
    -- has several; [] for a session recorded without GPS.
    segments TEXT NOT NULL,
    fetched_at timestamp NOT NULL
);

-- Each route simplified for the heatmap page (routes.heatmap_routes): built
-- from training_route the first time the page needs it, and again when the
-- route is fetched anew, which fetched_at, the route's, tells.
CREATE TABLE IF NOT EXISTS training_route_heatmap (
    session_id INTEGER PRIMARY KEY REFERENCES training_route (session_id) ON DELETE CASCADE,
    lines TEXT NOT NULL,  -- JSON: one encoded polyline (precision 5) per segment
    fetched_at timestamp NOT NULL
);

-- The competitions a user takes part in, one row whatever the number of years
-- they do it (training/competitions.py). One no session uses any more goes.
CREATE TABLE IF NOT EXISTS competition (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES app_user (id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',  -- http(s) only
    updated_at timestamp NOT NULL,
    CONSTRAINT unique_competition_name UNIQUE (user_id, name)
);

-- The sessions flagged as competitions: a row is the flag, and holds what is
-- that day's own. Apart from training_trainingsession so that no sync touches it.
CREATE TABLE IF NOT EXISTS training_competition (
    session_id INTEGER PRIMARY KEY REFERENCES training_trainingsession (id) ON DELETE CASCADE,
    competition_id INTEGER REFERENCES competition (id) ON DELETE SET NULL,  -- NULL until named
    ranking TEXT NOT NULL DEFAULT '',  -- free text, e.g. "12e / 340"
    updated_at timestamp NOT NULL,
    -- The results, an image or a PDF; all NULL without one.
    file_name TEXT,
    file_type TEXT,  -- MIME type, told from the content
    file_uploaded_at timestamp,
    file BLOB        -- last, so reading the other columns never loads it
);
CREATE INDEX IF NOT EXISTS training_competition_competition ON training_competition (competition_id);
