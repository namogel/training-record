"""The flow.polar.com calendar, reached with a browser session cookie.

AccessLink (v3 and v4) never exposes the id of Flow's session page
(/training/analysis/<id>); the web app's own calendar endpoint does. It is
undocumented and may change without notice. When it breaks, the Flow web app is
a React SPA: its routes are string literals in /flow-ui-mono/static/js/index.*.js.

Its `datetime` is naive *local* wall-clock time with a bogus "Z" appended.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import requests

BASE_URL = "https://flow.polar.com"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
# The endpoint rejects spans wider than 100 days.
CHUNK_DAYS = 100

logger = logging.getLogger(__name__)


class FlowError(RuntimeError):
    pass


def clean_cookie(value: str | None) -> str:
    """Accept a bare cookie string or a pasted `Cookie: ...` header, possibly wrapped."""
    cookie = (value or "").strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1]
    return " ".join(cookie.split())


class FlowClient:
    def __init__(self, cookie: str, timeout: float = 60.0) -> None:
        cookie = clean_cookie(cookie)
        if not cookie:
            raise FlowError("empty cookie")
        self._timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Cookie": cookie,
                "X-Requested-With": "XMLHttpRequest",
            }
        )

    def sessions(self, start: dt.date, end: dt.date) -> list[tuple[str, dt.datetime]]:
        """(Flow id, naive local start) of each training session from `start` to
        `end`, both inclusive, oldest first."""
        found: dict[str, dt.datetime] = {}
        cursor = start
        while cursor <= end:
            chunk_end = min(cursor + dt.timedelta(days=CHUNK_DAYS - 1), end)
            for entry in self._calendar(cursor, chunk_end):
                parsed = _parse_entry(entry)
                if parsed:
                    found[parsed[0]] = parsed[1]
            cursor = chunk_end + dt.timedelta(days=1)
        return sorted(found.items(), key=lambda item: item[1])

    def _calendar(self, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
        response = self._session.get(
            f"{BASE_URL}/training/getCalendarEvents",
            params={"start": start.strftime("%d.%m.%Y"), "end": end.strftime("%d.%m.%Y")},
            timeout=self._timeout,
        )
        # Logged out, Flow answers 200 with the app's HTML shell, or 401/403.
        if response.status_code in (401, 403) or "json" not in response.headers.get(
            "Content-Type", ""
        ).lower():
            raise FlowError(
                f"Flow did not accept the cookie (HTTP {response.status_code}) -- log in to "
                "flow.polar.com again and copy a fresh Cookie header"
            )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            payload = payload.get("data") or payload.get("events") or []
        logger.info("%s..%s: %d calendar entries", start, end, len(payload))
        return [entry for entry in payload if isinstance(entry, dict)]


def _parse_entry(entry: dict[str, Any]) -> tuple[str, dt.datetime] | None:
    if entry.get("eventType") not in (None, "exercise"):
        return None
    path = entry.get("url") or entry.get("listItemUrl") or ""
    if "/training/" not in path:
        return None
    flow_id = entry.get("listItemId") or entry.get("id") or path.rstrip("/").rsplit("/", 1)[-1]
    try:
        start = dt.datetime.fromisoformat(str(entry.get("datetime", "")).strip().rstrip("Z"))
    except ValueError:
        return None
    return str(flow_id), start.replace(tzinfo=None)
