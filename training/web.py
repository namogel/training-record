"""The session explorer: one static page and the JSON it loads, behind a login.

Anyone may sign up (one account per IP a day, see auth). Each user then
connects their Polar account and waits for their history to import (the
/polar pages) before they get to the explorer, which shows their sessions only.

    python -m training.web                            # http://localhost:8000
    flask --app training.web run --port 8000 --debug  # with reloading
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import os
import secrets
from urllib.parse import urlencode

from flask import Flask, g, redirect, render_template, request, send_file, session, url_for
from werkzeug.exceptions import RequestEntityTooLarge

from polar import accesslink
from polar.accesslink import AccessLinkError

from . import auth, competitions
from .db import PROJECT_ROOT, connect
from .models import SPORT_GROUPS, TrainingSession, sessions, sport_label
from .polar_token import DbTokenStore, PolarAccountTaken
from .routes import RouteNotFound, fetch_missing_routes, heatmap_routes, leg_route, missing_routes, session_route
from .sync import EARLIEST, import_step, sync

# Here rather than under __main__, so the sync's progress also shows in gunicorn's logs.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

SYNC_DAYS = 7  # how far back each step of the page's sync button looks

app = Flask(
    __name__, static_folder=PROJECT_ROOT / "static", template_folder=PROJECT_ROOT / "templates"
)
app.json.ensure_ascii = False
app.json.sort_keys = False

# Signs the session cookie, which holds who is logged in.
app.secret_key = os.environ.get("TRAINING_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError(
        "TRAINING_SECRET_KEY is not set: add one to .env, e.g. from"
        " `python -c 'import secrets; print(secrets.token_hex(32))'`"
    )
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    # Only over HTTPS: set when the app is served behind TLS.
    SESSION_COOKIE_SECURE=os.environ.get("TRAINING_SECURE_COOKIE") == "1",
    PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30),
)

PUBLIC_ENDPOINTS = {"login", "signup", "static"}
# Open to a logged-in user whose Polar history is not in yet.
POLAR_SETUP_ENDPOINTS = {"polar_setup", "polar_connect", "polar_callback", "polar_import", "logout"}

# Where Polar sends the user back after the consent page. It must be one of the
# client's redirect URLs at admin.polaraccesslink.com. Unset (local runs), it is
# this app's own callback URL as the browser reached it.
POLAR_REDIRECT_URI = os.environ.get("TRAINING_POLAR_REDIRECT_URI")

# A public Mapbox token (pk.…) for the explorer's map, which then uses Polar
# Flow's Mapbox styles. It ends up in the browser anyway: restrict it to this
# site's URLs in the Mapbox account. Unset, the map uses keyless tile servers.
MAPBOX_TOKEN = os.environ.get("TRAINING_MAPBOX_TOKEN", "")

# Behind a proxy (Fly.io's), every request comes from the proxy: the client's
# address is in a header the proxy sets. Only read when configured, since
# without that proxy anyone could send the header and pick their own IP.
CLIENT_IP_HEADER = os.environ.get("TRAINING_CLIENT_IP_HEADER")


def _client_ip() -> str:
    if CLIENT_IP_HEADER:
        return request.headers.get(CLIENT_IP_HEADER, "")
    return request.remote_addr or ""


@app.before_request
def check_request():
    # In place of CSRF tokens: browsers mark a request from another site's page.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        return {"message": "cross-site request refused"}, 403
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:  # None: a 404
        return None
    g.user = _session_user()
    if g.user is None:
        session.clear()
        if request.path.startswith("/api/"):
            return {"message": "login required"}, 401
        # Back to the same view, filters included, once logged in.
        target = request.full_path.rstrip("?")
        return redirect("/login" if target == "/" else f"/login?{urlencode({'next': target})}")
    if request.endpoint in POLAR_SETUP_ENDPOINTS or _polar_state(g.user.id)[0] == "ready":
        return None
    if request.path.startswith("/api/"):
        return {"message": "connect Polar first"}, 409
    return redirect(url_for("polar_setup"))


def _session_user() -> auth.User | None:
    user_id = session.get("user_id")
    if user_id is None:
        return None
    with connect() as conn:
        user = auth.get_user(conn, id=user_id)
    return user if user and session.get("token") == user.session_token else None


def _polar_state(user_id: int) -> tuple[str, dt.date | None]:
    """"unlinked" (no Polar yet), "importing" (the history is coming in) or
    "ready", and how far back the import has got."""
    with connect() as conn:
        row = conn.execute("SELECT imported_from FROM polar_account WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return "unlinked", None
    return ("importing" if row["imported_from"] else "ready"), row["imported_from"]


def _log_in(user: auth.User) -> None:
    session.clear()  # nothing from before the login carries over
    session.permanent = True
    session["user_id"] = user.id
    session["token"] = user.session_token


def _next_url() -> str:
    """Where to go after logging in: only a path on this site, never another host."""
    target = request.args.get("next", "")
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html", username="", error=None)
    username = request.form.get("username", "")
    try:
        with connect() as conn:
            user = auth.authenticate(conn, username, request.form.get("password", ""), _client_ip())
    except auth.Throttled as exc:
        minutes = -(-exc.retry_after // 60)
        error = f"Trop de tentatives. Réessayez dans {minutes} min."
        return (
            render_template("login.html", username=username, error=error),
            429,
            {"Retry-After": str(exc.retry_after)},
        )
    if user is None:
        error = "Identifiant ou mot de passe incorrect."
        return render_template("login.html", username=username, error=error), 401
    _log_in(user)
    return redirect(_next_url())


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        return render_template("signup.html", username="", error=None)
    username = request.form.get("username", "")
    password = request.form.get("password", "")

    def refuse(error: str, status: int = 400, headers: dict | None = None):
        return render_template("signup.html", username=username, error=error), status, headers or {}

    if not auth.USERNAME_PATTERN.fullmatch(auth.normalize(username)):
        return refuse(
            "L'identifiant doit faire de 3 à 150 caractères : lettres sans accent,"
            " chiffres et . _ @ -, en commençant par une lettre ou un chiffre."
        )
    if len(password) < auth.MIN_PASSWORD_LENGTH:
        return refuse(f"Le mot de passe doit faire au moins {auth.MIN_PASSWORD_LENGTH} caractères.")
    if request.form.get("password2") != password:
        return refuse("Les deux mots de passe diffèrent.")
    try:
        with connect() as conn:
            user = auth.register(conn, username, password, _client_ip())
    except auth.Throttled as exc:
        hours = -(-exc.retry_after // 3600)
        error = f"Un compte a déjà été créé depuis votre connexion aujourd'hui. Réessayez dans {hours} h."
        return refuse(error, 429, {"Retry-After": str(exc.retry_after)})
    except auth.UsernameTaken:
        return refuse("Cet identifiant est déjà pris.", 409)
    logger.info("new user %s", user.username)
    _log_in(user)
    return redirect(url_for("polar_setup"))


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")


# --- Connecting Polar ---


@app.get("/polar")
def polar_setup():
    """Connect Polar, then import the history, with the page driving polar_import."""
    return _polar_page()


def _polar_page(error: str | None = None, status: int = 200):
    state, imported_from = _polar_state(g.user.id)
    if state == "ready":  # also for an old callback URL opened again
        return redirect("/")
    page = render_template(
        "polar.html",
        state=state,
        error=error,
        username=g.user.username,
        imported_from=imported_from and imported_from.isoformat(),
        earliest=EARLIEST.isoformat(),
        today=dt.date.today().isoformat(),
    )
    return page, status


def _polar_redirect_uri() -> str:
    return POLAR_REDIRECT_URI or url_for("polar_callback", _external=True)


@app.get("/polar/connect")
def polar_connect():
    """To Polar's consent page, which comes back to polar_callback."""
    session["polar_state"] = secrets.token_urlsafe(24)
    try:
        url = accesslink.authorization_url(_polar_redirect_uri(), session["polar_state"])
    except AccessLinkError as exc:  # the app has no Polar client configured
        logger.error("Polar connect: %s", exc)
        return _polar_page("La connexion à Polar n'est pas configurée sur ce serveur.", 500)
    return redirect(url)


@app.get("/polar/callback")
def polar_callback():
    # The state proves the user started this from polar_connect: without it,
    # someone could link their own Polar account to the user's.
    expected = session.pop("polar_state", None)
    if not expected or not secrets.compare_digest(request.args.get("state", ""), expected):
        return _polar_page("La demande d'autorisation a expiré. Recommencez.", 400)
    if "code" not in request.args:
        # e.g. access_denied, when the user declines on Polar's page
        logger.info("Polar connect declined by %s: %s", g.user.username, request.args.get("error"))
        return _polar_page("Polar n'a pas donné l'accès. Recommencez pour autoriser la lecture de vos séances.", 400)
    try:
        DbTokenStore(g.user.id).save(accesslink.exchange_code(request.args["code"], _polar_redirect_uri()))
    except PolarAccountTaken:
        return _polar_page("Ce compte Polar est déjà relié à un autre utilisateur.", 409)
    except AccessLinkError as exc:
        logger.warning("Polar connect failed for %s: %s", g.user.username, exc)
        return _polar_page("Polar a refusé la connexion. Réessayez dans un moment.", 502)
    logger.info("%s connected Polar", g.user.username)
    return redirect(url_for("polar_setup"))


def _log_for(user: auth.User):
    """The sync's progress lines, in the logs with whose sync it is."""
    return lambda line: logger.info("%s: %s", user.username, line)


@app.post("/api/polar/import")
def polar_import():
    """One step of the history import (sync.import_step): the page calls it until done."""
    try:
        with connect() as conn:
            imported_from = import_step(conn, g.user.id, report=_log_for(g.user))
    except AccessLinkError as exc:
        logger.warning("Polar import failed for %s: %s", g.user.username, exc)
        return {"message": str(exc)}, 502
    except Exception as exc:
        logger.exception("Polar import failed for %s", g.user.username)
        return {"message": str(exc)}, 502
    return {"imported_from": imported_from.isoformat() if imported_from else None}


# --- The explorer ---


@app.get("/")
def session_list():
    """The explorer page; its data comes from session_data."""
    return app.send_static_file("index.html")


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
        "legs": [_leg_row(session, leg) for leg in session.triathlon_legs],
    }


def _leg_row(session: TrainingSession, leg: dict) -> dict:
    """What sets a triathlon's leg apart from its session, for the page to list
    it as a session of its own when filtering on the leg's sport."""
    started = dt.datetime.fromisoformat(leg["start"]) if leg["start"] else session.started_local
    duration, distance = leg["duration_s"], leg["distance_m"]
    return {
        "leg": leg["index"],
        "ts": int((session.started_at + (started - session.started_local)).timestamp()),
        "date": started.date().isoformat(),
        "time": f"{started:%H:%M}",
        "sport": leg["sport"],
        "pace": leg["sport"] == "RUNNING",
        "duration": round(duration, 1),
        "distance": _round(distance, 2),
        "speed": round(distance / duration * 3.6, 3) if distance else None,
        "ascent": _round(leg["ascent_m"], 2),
        "calories": None,
    }


@app.get("/api/sessions.json")
def session_data():
    """Every session plus the lookups the explorer needs, in one response.

    Sessions point at their place by id rather than repeating its name. Under
    100 KB gzipped for the whole history, so the page loads it once and
    filters locally instead of asking the server on every change.
    """
    with connect() as conn:
        rows = sessions(conn, "user_id = ?", (g.user.id,))
        places = conn.execute(
            "SELECT id, city, departement, latitude, longitude FROM training_place"
            " WHERE id IN (SELECT place_id FROM training_trainingsession WHERE user_id = ?)",
            (g.user.id,),
        ).fetchall()
        sports = {s.sport for s in rows} | {leg["sport"] for s in rows for leg in s.triathlon_legs}
        flagged = competitions.competitions(conn, g.user.id)
    return {
        "sessions": [_session_row(s) for s in rows],
        "places": {
            id: {"city": city, "departement": departement, "lat": lat, "lon": lon}
            for id, city, departement, lat, lon in places
        },
        "sports": {code: sport_label(code) for code in sports if code},
        "sport_groups": SPORT_GROUPS,
        "competitions": flagged,
        "today": dt.date.today().isoformat(),
        "mapbox_token": MAPBOX_TOKEN,
    }


@app.get("/api/sessions/<int:session_id>/route.json")
def session_route_data(session_id: int):
    """The session's GPS track as lines of [lat, lon], for the map.

    The first time, it comes from Polar (a second or so), then from the database.
    With `?leg=N`, only that leg of a triathlon.
    """
    leg = request.args.get("leg", type=int)
    with connect() as conn:
        found = sessions(conn, "id = ? AND user_id = ?", (session_id, g.user.id))
        if not found:
            return {"message": "no such session"}, 404
        try:
            segments = session_route(conn, found[0])
        except RouteNotFound as exc:
            logger.info("route of session %s: %s", session_id, exc)
            return {"message": "Polar n'a plus cette séance."}, 404
        except AccessLinkError as exc:
            logger.warning("route of session %s failed: %s", session_id, exc)
            return {"message": str(exc)}, 502
    if leg is not None:
        segments = leg_route(found[0], segments, leg)
    return {"segments": segments}


# --- Competitions ---


@app.route("/api/sessions/<int:session_id>/competition", methods=["POST", "PUT", "DELETE"])
def session_competition(session_id: int):
    """Flag the session as a competition (POST), save its details (PUT) or
    unflag it, which deletes them and the results file (DELETE)."""
    with connect() as conn:
        if request.method == "DELETE":
            competitions.unflag(conn, g.user.id, session_id)
            return {"competition": None}
        if request.method == "POST":
            competitions.flag(conn, g.user.id, session_id)
        else:
            values = request.get_json(silent=True)
            try:
                competitions.save_details(conn, g.user.id, session_id, values if isinstance(values, dict) else {})
            except competitions.InvalidCompetition as exc:
                return {"message": str(exc)}, 400
        return _competition_response(conn, session_id)


@app.route("/api/sessions/<int:session_id>/competition/file", methods=["GET", "POST", "DELETE"])
def competition_file(session_id: int):
    """The competition's results file: read it, upload one (form field "file"), delete it."""
    with connect() as conn:
        if request.method == "GET":
            found = competitions.competition_file(conn, g.user.id, session_id)
            if found is None:
                return {"message": "Fichier introuvable."}, 404
            name, file_type, content = found
            response = send_file(io.BytesIO(content), mimetype=file_type, download_name=name)
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        if request.method == "DELETE":
            competitions.delete_file(conn, g.user.id, session_id)
            return _competition_response(conn, session_id)
        # A little more than the file, for the form around it.
        request.max_content_length = competitions.MAX_FILE_BYTES + 64 * 1024
        try:
            upload = request.files.get("file")
            if upload is None:
                return {"message": "Aucun fichier reçu."}, 400
            competitions.save_file(conn, g.user.id, session_id, upload.filename or "", upload.read())
        except RequestEntityTooLarge:
            return {"message": f"Le fichier dépasse {competitions.MAX_FILE_BYTES // 1024 ** 2} Mo."}, 413
        except competitions.InvalidCompetition as exc:
            return {"message": str(exc)}, 400
        return _competition_response(conn, session_id)


def _competition_response(conn, session_id: int):
    """The competition as it now is; 404 if the session is not one, or not the user's."""
    found = competitions.competition(conn, g.user.id, session_id)
    if found is None:
        return {"message": "Cette séance n'est pas une compétition."}, 404
    return {"competition": found}


@app.put("/api/competitions/<int:competition_id>")
def competition_save(competition_id: int):
    """Save a competition's name and website, for every session of it."""
    values = request.get_json(silent=True)
    with connect() as conn:
        try:
            saved = competitions.save_competition(
                conn, g.user.id, competition_id, values if isinstance(values, dict) else {}
            )
        except competitions.InvalidCompetition as exc:
            return {"message": str(exc)}, 400
    if saved is None:
        return {"message": "Compétition introuvable."}, 404
    return {"competition": saved}


@app.get("/competitions")
def competitions_page():
    """Every competition with its participations; data from session_data."""
    return app.send_static_file("competitions.html")


@app.get("/heatmap")
def heatmap():
    """Every route on one map, coloured by how often it was taken; data from heatmap_data."""
    return app.send_static_file("heatmap.html")


@app.get("/api/heatmap.json")
def heatmap_data():
    """Every stored route, simplified and encoded, with its sport and day: the
    page filters them itself. `missing` counts the GPS sessions whose route has
    not been fetched from Polar yet, which the page then asks heatmap_fetch for."""
    with connect() as conn:
        routes = heatmap_routes(conn, g.user.id)
        missing = len(missing_routes(conn, g.user.id))
        sports = {row[0] for row in conn.execute(
            "SELECT DISTINCT sport FROM training_trainingsession WHERE user_id = ?", (g.user.id,)
        )}
    return {
        "routes": routes,
        "missing": missing,
        "sports": {code: sport_label(code) for code in sports if code},
        "today": dt.date.today().isoformat(),
        "mapbox_token": MAPBOX_TOKEN,
    }


@app.post("/api/heatmap/fetch")
def heatmap_fetch():
    """One step of fetching the missing routes from Polar, a few days at a time,
    going back from `before` (none: from the latest). `next` is the following
    step's `before`, null once done."""
    before = _parse_date((request.get_json(silent=True) or {}).get("before"))
    try:
        with connect() as conn:
            routes, next_before = fetch_missing_routes(conn, g.user.id, before)
            missing = len(missing_routes(conn, g.user.id, next_before)) if next_before else 0
    except AccessLinkError as exc:
        logger.warning("route fetch failed for %s: %s", g.user.username, exc)
        return {"message": str(exc)}, 502
    return {"routes": routes, "next": next_before and next_before.isoformat(), "missing": missing}


def _parse_date(value) -> dt.date | None:
    """A past ISO date from the page, or None for anything else."""
    try:
        day = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return day if day <= dt.date.today() else None


@app.post("/api/sync-polar")
def sync_polar():
    """One step of the page's "Synchro Polar" button: the AccessLink sync over a week.

    The first step covers the past week, up to today. When every session it
    found was new, the sync may have missed more: `next` then gives the
    `until` for the page to sync the week before, and so on until a week
    holds a session already stored, or none at all. Each step takes a few
    seconds; the page then reloads session_data and works out what is new.
    """
    until = _parse_date((request.get_json(silent=True) or {}).get("until"))
    since = max((until or dt.date.today()) - dt.timedelta(days=SYNC_DAYS), EARLIEST)
    try:
        with connect() as conn:
            result = sync(conn, g.user.id, since, until, report=_log_for(g.user))
    except AccessLinkError as exc:  # Polar said no: token, maintenance, API error
        logger.warning("Polar sync failed: %s", exc)
        return {"message": str(exc)}, 502
    except Exception as exc:  # anything else is a bug or the network: keep the trace
        logger.exception("Polar sync failed")
        return {"message": str(exc)}, 502
    more = result.fetched and result.new == result.fetched and since > EARLIEST
    return {"message": result.summary, "next": since.isoformat() if more else None}


if __name__ == "__main__":
    app.run(port=8000)
