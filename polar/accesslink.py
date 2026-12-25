"""Polar's official AccessLink API (v4): OAuth and the training sessions list.

Setup: create a client at https://admin.polaraccesslink.com, with the web app's
callback as redirect URL (see training.web), then put POLAR_CLIENT_ID and
POLAR_CLIENT_SECRET in .env.

Access tokens last 12 hours; the refresh token renews them without a browser.
Tokens rotate on refresh, so the client hands every renewed token back to its
store: the training app keeps them in its database (training/polar_token.py).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import os
import time
from typing import Any, Protocol
from urllib.parse import urlencode

import requests

AUTHORIZE_URL = "https://auth.polar.com/oauth/authorize"
TOKEN_URL = "https://auth.polar.com/oauth/token"
API_BASE = "https://www.polaraccesslink.com/v4/data"
SCOPES = ("training_sessions:read", "sports:read")

# Refresh a little before the deadline rather than fail a request on the edge.
EXPIRY_MARGIN_SECONDS = 300
# The list endpoint accepts at most 90 days per request.
MAX_RANGE_DAYS = 90

logger = logging.getLogger(__name__)


class AccessLinkError(RuntimeError):
    pass


class TokenStore(Protocol):
    """Where a client keeps its token, including every renewal."""

    def load(self) -> dict[str, Any] | None: ...

    def save(self, token: dict[str, Any]) -> None: ...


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


def authorization_url(redirect_uri: str, state: str) -> str:
    """Polar's consent page, which comes back to redirect_uri with a code and `state`."""
    client_id, _ = _credentials()
    return AUTHORIZE_URL + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
        }
    )


def exchange_code(code: str, redirect_uri: str) -> dict[str, Any]:
    """The token for an authorization code; redirect_uri must be the one the code was asked with."""
    client_id, client_secret = _credentials()
    return _token_request(
        client_id,
        client_secret,
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
    )


def polar_user_id(token: dict[str, Any]) -> str:
    """The Polar account a token belongs to: the `sub` of its access token, a JWT.

    Read without checking the signature, which is fine for a token that came
    straight from Polar's token endpoint over TLS.
    """
    try:
        payload = token["access_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(claims["sub"])
    except (KeyError, IndexError, ValueError) as exc:
        raise AccessLinkError(f"cannot read the Polar user id from the access token: {exc!r}") from None


class AccessLinkClient:
    """Authenticated v4 client that renews its access token as needed."""

    def __init__(self, store: TokenStore) -> None:
        self.store = store
        self._client_id, self._client_secret = _credentials()
        token = self.store.load()
        if not token:
            raise AccessLinkError(f"no token in {self.store} -- connect Polar first")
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

    legs = [
        {
            "sport": catalog.get(str((e.get("sport") or {}).get("id", "")), ("", ""))[0],
            "start": e.get("startTime"),  # local wall-clock time
            "duration_s": ms / 1000 if (ms := _number(e.get("durationMillis"))) is not None else None,
            "distance_m": _number(e.get("distanceMeters")),
            "ascent_m": _number(e.get("ascentMeters")),
        }
        for e in exercises
    ]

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
        "legs": legs if len(legs) > 1 else None,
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

