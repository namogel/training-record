"""Polar's official AccessLink API (v4), for syncing sessions without a browser cookie.

    python -m polar.accesslink authorize   # one-off: grant access in the browser
    python -m polar.accesslink check       # list recent sessions with the saved token

Setup: create a client at https://admin.polaraccesslink.com with the redirect URL
below, then put POLAR_CLIENT_ID and POLAR_CLIENT_SECRET in .env.

Access tokens last 12 hours; the refresh token renews them, so after `authorize`
the stored token keeps working without a browser. Tokens rotate on refresh,
which is why they live in their own file rather than in .env. The training app
keeps its token in its database instead: see training/polar_token.py.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import http.server
import json
import logging
import os
import secrets
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from dotenv import load_dotenv

AUTHORIZE_URL = "https://auth.polar.com/oauth/authorize"
TOKEN_URL = "https://auth.polar.com/oauth/token"
API_BASE = "https://www.polaraccesslink.com/v4/data"
DEFAULT_REDIRECT_URI = "http://localhost:8765/callback"
SCOPES = ("training_sessions:read", "sports:read")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKEN_FILE = PROJECT_ROOT / ".polar_token.json"

# Refresh a little before the deadline rather than fail a request on the edge.
EXPIRY_MARGIN_SECONDS = 300
AUTHORIZE_TIMEOUT_SECONDS = 300
# The list endpoint accepts at most 90 days per request.
MAX_RANGE_DAYS = 90

logger = logging.getLogger(__name__)


class AccessLinkError(RuntimeError):
    pass


class TokenStore:
    """The token response on disk, readable by the owner only."""

    def __init__(self, path: Path = TOKEN_FILE) -> None:
        self.path = path

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self, token: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(token, indent=2), encoding="utf-8")
        self.path.chmod(0o600)

    def __str__(self) -> str:
        return str(self.path)


def _credentials() -> tuple[str, str]:
    client_id = os.environ.get("POLAR_CLIENT_ID", "")
    client_secret = os.environ.get("POLAR_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        raise AccessLinkError(
            "set POLAR_CLIENT_ID and POLAR_CLIENT_SECRET in .env "
            "(from your client at https://admin.polaraccesslink.com)"
        )
    return client_id, client_secret


def _json(response: requests.Response, what: str) -> Any:
    """The response's JSON body. During maintenance Polar answers with an HTML
    page and a 200 status, which would otherwise surface as a JSON syntax error."""
    try:
        return response.json()
    except ValueError:
        if "maintenance" in response.text.lower():
            raise AccessLinkError(f"Polar is down for maintenance ({what}), try again later") from None
        raise AccessLinkError(
            f"{what}: expected JSON, got {response.headers.get('content-type')} "
            f"{response.text[:200]!r}"
        ) from None


def _token_request(
    client_id: str, client_secret: str, data: dict[str, str], token_url: str = TOKEN_URL
) -> dict[str, Any]:
    response = requests.post(
        token_url,
        data=data,
        auth=(client_id, client_secret),
        headers={"Accept": "application/json;charset=UTF-8"},
        timeout=30,
    )
    if response.status_code != 200:
        raise AccessLinkError(
            f"token request failed: HTTP {response.status_code} {response.text[:300]}"
        )
    token = _json(response, "token request")
    token["expires_at"] = time.time() + float(token.get("expires_in", 0))
    return token


def _wait_for_code(redirect_uri: str, state: str) -> str:
    """Serve the redirect URI once and return the authorization code it receives."""
    target = urlparse(redirect_uri)
    if target.scheme != "http" or target.hostname not in ("localhost", "127.0.0.1"):
        raise AccessLinkError(f"redirect URI must be a local http:// URL, got {redirect_uri}")
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 -- http.server naming
            url = urlparse(self.path)
            if url.path != target.path:
                self.send_error(404)
                return
            params = {k: v[0] for k, v in parse_qs(url.query).items()}
            if params.get("state") != state:
                result["error"] = "state mismatch (possible CSRF), try again"
            elif "error" in params:
                result["error"] = params.get("error_description") or params["error"]
            elif "code" in params:
                result["code"] = params["code"]
            else:
                result["error"] = "no authorization code in the redirect"
            ok = "code" in result
            body = (
                "<h1>Autorisation reçue</h1><p>Vous pouvez fermer cet onglet.</p>"
                if ok
                else f"<h1>Échec de l'autorisation</h1><p>{html.escape(result['error'])}</p>"
            )
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer((target.hostname, target.port or 80), Handler)
    server.timeout = 1
    deadline = time.monotonic() + AUTHORIZE_TIMEOUT_SECONDS
    try:
        while not result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "code" not in result:
        raise AccessLinkError(result.get("error", "timed out waiting for the authorization"))
    return result["code"]


def authorize(store: TokenStore, redirect_uri: str, open_browser: bool = True) -> dict[str, Any]:
    client_id, client_secret = _credentials()
    state = secrets.token_urlsafe(24)
    url = AUTHORIZE_URL + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
        }
    )
    print(f"Open this URL to grant access (it should open by itself):\n\n  {url}\n")
    if open_browser:
        webbrowser.open(url)
    code = _wait_for_code(redirect_uri, state)
    token = _token_request(
        client_id,
        client_secret,
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
    )
    store.save(token)
    return token


class AccessLinkClient:
    """Authenticated v4 client that renews its access token as needed."""

    def __init__(self, store: TokenStore | None = None) -> None:
        self.store = store or TokenStore()
        self._client_id, self._client_secret = _credentials()
        token = self.store.load()
        if not token:
            raise AccessLinkError(
                f"no token in {self.store} -- run `python -m training.polar_token authorize`"
            )
        self._token = token
        self._session = requests.Session()

    def _access_token(self) -> str:
        if time.time() < self._token.get("expires_at", 0) - EXPIRY_MARGIN_SECONDS:
            return self._token["access_token"]
        refresh_token = self._token.get("refresh_token")
        if not refresh_token:
            raise AccessLinkError("access token expired and no refresh token -- re-run authorize")
        logger.info("refreshing AccessLink access token")
        renewed = _token_request(
            self._client_id,
            self._client_secret,
            {"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        # Keep the previous refresh token if the server did not rotate it.
        renewed.setdefault("refresh_token", refresh_token)
        self._token = renewed
        self.store.save(renewed)
        return renewed["access_token"]

    def get(self, path: str, **params: Any) -> Any:
        response = self._session.get(
            f"{API_BASE}{path}",
            params=params,
            headers={
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
            },
            timeout=60,
        )
        if response.status_code != 200:
            raise AccessLinkError(
                f"GET {path} failed: HTTP {response.status_code} {response.text[:300]}"
            )
        return _json(response, f"GET {path}")

    def training_sessions(self, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
        """Sessions from `start` (inclusive) to `end` (exclusive), in 90-day requests."""
        sessions: list[dict[str, Any]] = []
        cursor = start
        while cursor < end:
            chunk_end = min(cursor + dt.timedelta(days=MAX_RANGE_DAYS), end)
            # Despite the spec saying "date", the API only parses a naive datetime:
            # both a bare date and a trailing "Z" are rejected with HTTP 400.
            payload = self.get(
                "/training-sessions/list",
                **{"from": f"{cursor.isoformat()}T00:00:00", "to": f"{chunk_end.isoformat()}T00:00:00"},
            )
            sessions.extend(_extract_sessions(payload))
            cursor = chunk_end
        return sessions


def sports_catalog(client: AccessLinkClient) -> dict[str, tuple[str, str]]:
    """v4 sport id -> (name, parent name). Names match Flow's (RUNNING, CYCLING...).

    A sport without a parent is its own parent, as Flow reports RUNNING's.
    """
    entries = client.get("/sports/list")
    names = {str(e["id"]["id"]): e["name"] for e in entries}
    catalog = {}
    for entry in entries:
        sport_id = str(entry["id"]["id"])
        parent_id = str((entry.get("parentSport") or {}).get("id", sport_id))
        catalog[sport_id] = (entry["name"], names.get(parent_id, entry["name"]))
    return catalog


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_session(payload: dict[str, Any], catalog: dict[str, tuple[str, str]]) -> dict[str, Any]:
    """Flatten a v4 training session into the fields training.importing expects.

    v4 has no speed in the list response, so the average is distance over duration
    and the maximum is unknown. startTime is local wall-clock time, like Flow's.
    """
    exercises = [e for e in payload.get("exercises") or [] if isinstance(e, dict)]
    first = exercises[0] if exercises else {}
    started_local = dt.datetime.fromisoformat(payload["startTime"]).replace(tzinfo=None)
    offset = int(payload.get("timezoneOffsetMinutes") or first.get("timezoneOffsetMinutes") or 0)

    duration_ms = _number(payload.get("durationMillis"))
    duration_s = duration_ms / 1000 if duration_ms is not None else None
    distance_m = _number(payload.get("distanceMeters"))
    sport_id = str((payload.get("sport") or first.get("sport") or {}).get("id", ""))
    sport, parent = catalog.get(sport_id, (None, None))
    ascents = [_number(e.get("ascentMeters")) for e in exercises]
    descents = [_number(e.get("descentMeters")) for e in exercises]

    return {
        "accesslink_id": payload["identifier"]["id"],
        "exercise_id": str((first.get("identifier") or {}).get("id", "")),
        "started_at": (started_local - dt.timedelta(minutes=offset)).replace(tzinfo=dt.UTC),
        "started_local": started_local,
        "timezone_offset_minutes": offset,
        "sport": sport,
        "sport_id": sport_id,
        "sport_parent": parent,
        "duration_s": duration_s,
        "distance_m": distance_m,
        "calories": payload.get("calories"),
        "ascent_m": sum(a for a in ascents if a is not None) if any(a is not None for a in ascents) else None,
        "descent_m": sum(d for d in descents if d is not None) if any(d is not None for d in descents) else None,
        "avg_speed_kmh": distance_m / duration_s * 3.6 if distance_m and duration_s else None,
        "max_speed_kmh": None,
        "hr_avg": payload.get("hrAvg"),
        "hr_max": payload.get("hrMax"),
        "latitude": _number(payload.get("latitude")),
        "longitude": _number(payload.get("longitude")),
        "device": (payload.get("product") or {}).get("modelName") or None,
        "note": None,
        "name": payload.get("name") or None,
    }


def _extract_sessions(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("trainingSessions", "training_sessions", "sessions", "data"):
            if isinstance(payload.get(key), list):
                return payload[key]
        # A range with no sessions comes back as {}, without the key at all.
        if not payload:
            return []
    raise AccessLinkError(f"unexpected list response shape: {str(payload)[:300]}")


def main(argv: list[str] | None = None, store: TokenStore | None = None) -> int:
    """The CLI; `store` replaces the token file (training.polar_token uses the database)."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    auth = sub.add_parser("authorize", help="grant access in the browser and save the token")
    auth.add_argument("--no-browser", action="store_true", help="only print the URL")
    check = sub.add_parser("check", help="list recent sessions with the saved token")
    check.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    load_dotenv(PROJECT_ROOT / ".env")
    redirect_uri = os.environ.get("POLAR_REDIRECT_URI", DEFAULT_REDIRECT_URI)
    store = store or TokenStore()

    try:
        if args.command == "authorize":
            token = authorize(store, redirect_uri, open_browser=not args.no_browser)
            print(
                f"Token saved to {store} "
                f"(expires in {int(token.get('expires_in', 0)) // 3600} h, "
                f"refresh token: {'yes' if token.get('refresh_token') else 'NO'})."
            )
        else:
            today = dt.date.today()
            sessions = AccessLinkClient(store).training_sessions(
                today - dt.timedelta(days=args.days), today + dt.timedelta(days=1)
            )
            print(f"{len(sessions)} sessions in the last {args.days} days")
            if sessions:
                print("most recent, raw:")
                print(json.dumps(sessions[-1], indent=2, ensure_ascii=False)[:1500])
    except AccessLinkError as exc:
        logging.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
