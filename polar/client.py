"""Client for the flow.polar.com web API.

Polar's official AccessLink API only exposes exercises synced after an app is
registered, so it cannot reach existing history. These are the endpoints the
Flow web app calls; they are undocumented and may change without notice.

Two generations of endpoint coexist. The legacy calendar endpoint still serves
JSON, while everything else moved under /api when Flow became a React app:

    /training/getCalendarEvents          session ids for a date range
    /api/training/analysis/{id}/summary  every field we need, ~3 kB
    /api/export/training/{fmt}/{id}      TCX/GPX/CSV/FIT track data, ~MBs
    /api/sports                          sport id -> name
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

import requests

BASE_URL = "https://flow.polar.com"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

# getCalendarEvents rejects any span wider than 100 days ("Time between start and
# end date is N days which exceeds maximum time frame of 100 days"), so long
# ranges are requested in chunks. A chunk of N days spans N-1 days end to end.
CHUNK_DAYS = 100

logger = logging.getLogger(__name__)


class PolarFlowError(RuntimeError):
    pass


class PolarLoginError(PolarFlowError):
    pass


@dataclass(frozen=True)
class Activity:
    """A calendar entry.

    `start` is naive *local* wall-clock time. The calendar endpoint suffixes it
    with "Z", but that is a lie -- see summary.py. It is used only for ordering
    and log output; the authoritative timestamp comes from the summary.
    """

    polar_id: str
    path: str
    start: dt.datetime | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)


def _first(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return None


def _parse_local_datetime(value: Any) -> dt.datetime | None:
    """Parse to a naive datetime, discarding any timezone designator."""
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e11 else value
        return dt.datetime.fromtimestamp(seconds, dt.UTC).replace(tzinfo=None)
    if not isinstance(value, str):
        return None
    text = value.strip().rstrip("Z")
    try:
        return dt.datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


def _hidden_form_fields(html: str) -> dict[str, str]:
    """Carry over hidden inputs (CSRF tokens and friends) without knowing their names."""
    fields: dict[str, str] = {}
    for tag in re.findall(r"<input[^>]*>", html, re.IGNORECASE):
        if not re.search(r'type=["\']hidden["\']', tag, re.IGNORECASE):
            continue
        name = re.search(r'name=["\']([^"\']+)["\']', tag, re.IGNORECASE)
        if not name:
            continue
        value = re.search(r'value=["\']([^"\']*)["\']', tag, re.IGNORECASE)
        fields[name.group(1)] = value.group(1) if value else ""
    return fields


def _as_activity(entry: dict[str, Any]) -> Activity | None:
    if entry.get("eventType") not in (None, "exercise"):
        return None
    path = _first(entry, "url", "listItemUrl")
    if not isinstance(path, str) or "/training/" not in path:
        return None
    if not path.startswith("/"):
        path = "/" + path.removeprefix(BASE_URL).lstrip("/")
    polar_id = _first(entry, "listItemId", "id")
    if polar_id is None:
        polar_id = path.rstrip("/").rsplit("/", 1)[-1]
    return Activity(
        polar_id=str(polar_id),
        path=path,
        start=_parse_local_datetime(_first(entry, "datetime", "start")),
        raw=entry,
    )


def _looks_like_html(body: bytes) -> bool:
    head = body[:200].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


class PolarFlowClient:
    """Authenticates with a browser session cookie, or by posting the login form."""

    def __init__(
        self,
        *,
        cookie: str | None = None,
        email: str | None = None,
        password: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._cookie = _clean_cookie(cookie)
        self._email = email
        self._password = password
        if not self._cookie and not (email and password):
            raise PolarLoginError(
                "set POLAR_COOKIE, or both POLAR_EMAIL and POLAR_PASSWORD, in .env"
            )
        self._timeout = timeout
        self._sports: dict[int, str] | None = None
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        )
        if self._cookie:
            self._session.headers["Cookie"] = self._cookie

    @classmethod
    def from_env(cls, **kwargs: Any) -> "PolarFlowClient":
        return cls(
            cookie=os.environ.get("POLAR_COOKIE"),
            email=os.environ.get("POLAR_EMAIL"),
            password=os.environ.get("POLAR_PASSWORD"),
            **kwargs,
        )

    def __enter__(self) -> "PolarFlowClient":
        self.login()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._session.close()

    def login(self) -> None:
        if self._cookie:
            self._assert_authenticated()
            logger.info("authenticated with POLAR_COOKIE")
            return

        page = self._session.get(f"{BASE_URL}/login", timeout=self._timeout)
        page.raise_for_status()
        payload = _hidden_form_fields(page.text)
        payload.update(
            {"email": self._email, "password": self._password, "returnUrl": "/"}
        )
        response = self._session.post(
            f"{BASE_URL}/login",
            data=payload,
            headers={"Referer": f"{BASE_URL}/login", "Origin": BASE_URL},
            timeout=self._timeout,
        )
        response.raise_for_status()
        self._assert_authenticated()
        logger.info("logged in to Polar Flow as %s", self._email)

    def _assert_authenticated(self) -> None:
        """A logged-out session serves the app shell instead of JSON."""
        today = dt.date.today()
        response = self._session.get(
            f"{BASE_URL}/training/getCalendarEvents",
            params={"start": _fmt_date(today), "end": _fmt_date(today)},
            headers={"X-Requested-With": "XMLHttpRequest"},
            timeout=self._timeout,
        )
        content_type = response.headers.get("Content-Type", "")
        if response.status_code == 200 and "json" in content_type.lower():
            return
        hint = (
            "POLAR_COOKIE looks stale -- log in to flow.polar.com again and re-copy it."
            if self._cookie
            else "Credentials may be wrong. Flow login now has a reCAPTCHA, so "
            "POLAR_COOKIE is the reliable option."
        )
        raise PolarLoginError(
            f"Polar Flow did not accept the session (HTTP {response.status_code}, "
            f"Content-Type {content_type!r}). {hint}"
        )

    def _raise_if_unauthorized(self, response: requests.Response) -> None:
        """A long backfill can outlive its cookie; fail with the useful message."""
        if response.status_code not in (401, 403):
            return
        raise PolarLoginError(
            f"Polar Flow returned HTTP {response.status_code} partway through. "
            + (
                "POLAR_COOKIE has expired -- log in to flow.polar.com again, re-copy "
                "it, and re-run: sessions already on disk are skipped."
                if self._cookie
                else "The login session was rejected."
            )
        )

    def _get_json(self, url: str, **kwargs: Any) -> Any:
        response = self._session.get(url, timeout=self._timeout, **kwargs)
        if response.status_code == 404:
            return None
        self._raise_if_unauthorized(response)
        response.raise_for_status()
        if "json" not in response.headers.get("Content-Type", "").lower():
            raise PolarFlowError(f"expected JSON from {url}, got the app shell")
        return response.json()

    def sports(self) -> dict[int, str]:
        """Sport id -> name, fetched once per client."""
        if self._sports is None:
            payload = self._get_json(f"{BASE_URL}/api/sports") or {}
            entries = payload.get("sports", payload) if isinstance(payload, dict) else payload
            self._sports = {
                s["id"]: s["name"] for s in entries if "id" in s and "name" in s
            }
            logger.debug("loaded %d sport names", len(self._sports))
        return self._sports

    def calendar_events(self, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
        """Raw calendar entries for the range, requested in chunks."""
        events: list[dict[str, Any]] = []
        for chunk_start, chunk_end in _chunk_range(start, end, CHUNK_DAYS):
            payload = self._get_json(
                f"{BASE_URL}/training/getCalendarEvents",
                params={"start": _fmt_date(chunk_start), "end": _fmt_date(chunk_end)},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            if isinstance(payload, dict):
                payload = payload.get("data") or payload.get("events") or []
            logger.info("%s..%s: %d entries", chunk_start, chunk_end, len(payload or []))
            events.extend(payload or [])
        return events

    @staticmethod
    def activities(events: list[dict[str, Any]]) -> list[Activity]:
        """Training sessions among calendar entries, oldest first, deduplicated."""
        seen: set[str] = set()
        activities = []
        for entry in events:
            activity = _as_activity(entry) if isinstance(entry, dict) else None
            if activity is None or activity.polar_id in seen:
                continue
            seen.add(activity.polar_id)
            activities.append(activity)
        activities.sort(key=lambda a: (a.start is None, a.start))
        return activities

    def summary(self, polar_id: str) -> dict[str, Any] | None:
        """Full session summary, or None if Polar no longer has the session."""
        return self._get_json(f"{BASE_URL}/api/training/analysis/{polar_id}/summary")

    def download_export(self, polar_id: str, fmt: str) -> bytes | None:
        """Track export bytes, or None when unavailable for this session."""
        response = self._session.get(
            f"{BASE_URL}/api/export/training/{fmt}/{polar_id}",
            params={"compress": "false"},
            timeout=self._timeout,
        )
        if response.status_code == 404:
            return None
        self._raise_if_unauthorized(response)
        response.raise_for_status()
        body = response.content
        if not body or _looks_like_html(body):
            logger.warning("%s export for %s came back as HTML, not data", fmt, polar_id)
            return None
        return body


def _clean_cookie(value: str | None) -> str | None:
    """Accept a bare cookie string or a pasted `Cookie: ...` header, possibly wrapped."""
    if not value:
        return None
    cookie = value.strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1]
    return " ".join(cookie.split()) or None


def _fmt_date(value: dt.date) -> str:
    return value.strftime("%d.%m.%Y")


def _chunk_range(
    start: dt.date, end: dt.date, days: int
) -> Iterator[tuple[dt.date, dt.date]]:
    if start > end:
        raise ValueError(f"start {start} is after end {end}")
    cursor = start
    step = dt.timedelta(days=days)
    while cursor <= end:
        chunk_end = min(cursor + step - dt.timedelta(days=1), end)
        yield cursor, chunk_end
        cursor = chunk_end + dt.timedelta(days=1)
