"""The session explorer: one static page and the JSON it loads, behind a login.

    python -m training.web                            # http://localhost:8000
    flask --app training.web run --port 8000 --debug  # with reloading
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
from urllib.parse import urlencode

from flask import Flask, redirect, render_template, request, session

from polar.accesslink import AccessLinkError

from . import auth
from .db import PROJECT_ROOT, connect
from .models import TrainingSession, sessions, sport_label
from .sync import sync

# Here rather than under __main__, so the sync's progress also shows in gunicorn's logs.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

SYNC_DAYS = 7  # how far back the page's sync button looks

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

PUBLIC_ENDPOINTS = {"login", "static"}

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
    # In place of CSRF tokens: browsers mark a post from another site's page.
    if request.method == "POST" and request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        return {"message": "cross-site request refused"}, 403
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:  # None: a 404
        return None
    if _session_user():
        return None
    session.clear()
    if request.path.startswith("/api/"):
        return {"message": "login required"}, 401
    # Back to the same view, filters included, once logged in.
    target = request.full_path.rstrip("?")
    return redirect("/login" if target == "/" else f"/login?{urlencode({'next': target})}")


def _session_user() -> auth.User | None:
    user_id = session.get("user_id")
    if user_id is None:
        return None
    with connect() as conn:
        user = auth.get_user(conn, id=user_id)
    return user if user and session.get("token") == user.session_token else None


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
    session.clear()  # nothing from before the login carries over
    session.permanent = True
    session["user_id"] = user.id
    session["token"] = user.session_token
    return redirect(_next_url())


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")


def _round_up(value: float, step: int) -> int:
    return int(math.ceil((value or 0) / step) * step) or step


def slider_bounds(conn) -> dict[str, int]:
    """Upper ends of the range sliders, from the whole dataset so they stay put."""
    seconds, distance, ascent = conn.execute(
        "SELECT max(duration), max(distance_m), max(ascent_m) FROM training_trainingsession"
    ).fetchone()
    return {
        "duration": _round_up((seconds or 0) / 60, 30),
        "distance": _round_up((distance or 0) / 1000, 10),
        "ascent": _round_up(ascent or 0, 100),
    }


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
    }


@app.get("/api/sessions.json")
def session_data():
    """Every session plus the lookups the explorer needs, in one response.

    Sessions point at their place by id rather than repeating its name. Under
    100 KB gzipped for the whole history, so the page loads it once and
    filters locally instead of asking the server on every change.
    """
    with connect() as conn:
        rows = sessions(conn)
        places = conn.execute(
            "SELECT id, city, departement, latitude, longitude FROM training_place"
            " WHERE id IN (SELECT place_id FROM training_trainingsession)"
        ).fetchall()
        sports = [s for (s,) in conn.execute("SELECT DISTINCT sport FROM training_trainingsession")]
        bounds = slider_bounds(conn)
    return {
        "sessions": [_session_row(s) for s in rows],
        "places": {
            id: {"city": city, "departement": departement, "lat": lat, "lon": lon}
            for id, city, departement, lat, lon in places
        },
        "sports": {code: sport_label(code) for code in sports if code},
        "bounds": bounds,
        "today": dt.date.today().isoformat(),
    }


@app.post("/api/sync-polar")
def sync_polar():
    """The page's "Synchro Polar" button: the regular AccessLink sync over the past week.

    Runs in the request, which takes a few seconds for a week of sessions. The
    page then reloads session_data and works out what is new itself.
    """
    since = dt.date.today() - dt.timedelta(days=SYNC_DAYS)
    try:
        with connect() as conn:
            summary = sync(conn, since, report=logger.info)
    except AccessLinkError as exc:  # Polar said no: token, maintenance, API error
        logger.warning("Polar sync failed: %s", exc)
        return {"message": str(exc)}, 502
    except Exception as exc:  # anything else is a bug or the network: keep the trace
        logger.exception("Polar sync failed")
        return {"message": str(exc)}, 502
    return {"message": summary}


if __name__ == "__main__":
    app.run(port=8000)
