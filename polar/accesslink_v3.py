"""Experiment: can AccessLink v3 recover Flow's training-session id?

v4 does not expose the id that Polar Flow's session page (/training/analysis/<id>)
needs. v3 has two candidates, both to be checked against a real Flow URL:
  - GET /v3/exercises returns a *hashed* id (e.g. "2AC312F"), shown here decoded as hex;
  - the older exercise-transaction flow returned an integer "Id of the training
    session". It is gone from the published spec, so it may no longer answer.

    python -m polar.accesslink_v3 authorize   # separate v3 consent + one-time registration
    python -m polar.accesslink_v3 probe       # after a workout uploaded post-registration

v3 only returns exercises uploaded *after* registration, within the last 30 days.
The probe never commits a transaction, so it consumes nothing on Polar's side.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import secrets
import sys
import webbrowser
from typing import Any
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv

from .accesslink import (
    DEFAULT_REDIRECT_URI,
    PROJECT_ROOT,
    AccessLinkClient,
    AccessLinkError,
    TokenStore,
    _credentials,
    _token_request,
    _wait_for_code,
)

AUTHORIZE_URL = "https://flow.polar.com/oauth2/authorization"
TOKEN_URL = "https://polarremote.com/v2/oauth2/token"
API = "https://www.polaraccesslink.com/v3"
SCOPE = "accesslink.read_all"
TOKEN_FILE = PROJECT_ROOT / ".polar_token_v3.json"

logger = logging.getLogger(__name__)


def _headers(token: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {token['access_token']}", "Accept": "application/json"}


def authorize(store: TokenStore, redirect_uri: str, open_browser: bool = True) -> dict[str, Any]:
    client_id, client_secret = _credentials()
    state = secrets.token_urlsafe(24)
    url = AUTHORIZE_URL + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": SCOPE,
            "state": state,
        }
    )
    print(f"Open this URL to grant v3 access (it should open by itself):\n\n  {url}\n")
    if open_browser:
        webbrowser.open(url)
    code = _wait_for_code(redirect_uri, state)
    token = _token_request(
        client_id,
        client_secret,
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
        token_url=TOKEN_URL,
    )
    store.save(token)

    # v3 serves no data until the user is registered with the client.
    response = requests.post(
        f"{API}/users",
        json={"member-id": f"training-record-{token.get('x_user_id', 'me')}"},
        headers={**_headers(token), "Content-Type": "application/json"},
        timeout=30,
    )
    if response.status_code == 200:
        print("Registered with AccessLink v3.")
    elif response.status_code == 409:
        print("Already registered with AccessLink v3.")
    else:
        raise AccessLinkError(
            f"user registration failed: HTTP {response.status_code} {response.text[:300]}"
        )
    return token


def _hex_to_int(value: str) -> int | None:
    try:
        return int(value, 16)
    except (TypeError, ValueError):
        return None


def probe(store: TokenStore) -> None:
    token = store.load()
    if not token:
        raise AccessLinkError("no v3 token -- run `python -m polar.accesslink_v3 authorize`")
    headers = _headers(token)

    # v4, for the same sessions, to line them up by start time.
    v4 = AccessLinkClient()
    today = dt.date.today()
    v4_by_start = {
        s["startTime"][:19]: s
        for s in v4.training_sessions(today - dt.timedelta(days=31), today + dt.timedelta(days=1))
    }

    print("== 1. GET /v3/exercises (hashed ids) ==")
    response = requests.get(f"{API}/exercises", headers=headers, timeout=60)
    if response.status_code != 200:
        print(f"   HTTP {response.status_code} {response.text[:200]}")
    else:
        exercises = response.json()
        if not exercises:
            print("   none yet -- v3 only lists workouts uploaded after registration")
        for ex in exercises:
            match = v4_by_start.get(str(ex.get("start-time", ""))[:19], {})
            v4_exercise = next(iter(match.get("exercises") or []), {})
            print(
                f"   start {ex.get('start-time')}  v3 hashed id {ex.get('id')!r} "
                f"(as hex: {_hex_to_int(ex.get('id'))})  "
                f"v4 exercise id {v4_exercise.get('identifier', {}).get('id')}"
            )

    print("\n== 2. exercise transactions (integer ids; undocumented now) ==")
    user_id = token.get("x_user_id")
    response = requests.post(
        f"{API}/users/{user_id}/exercise-transactions", headers=headers, timeout=60
    )
    if response.status_code == 204:
        print("   endpoint answers, but no new exercises in a transaction (HTTP 204)")
        return
    if response.status_code != 201:
        print(f"   HTTP {response.status_code} {response.text[:200]}")
        return
    transaction = response.json()
    listing = requests.get(transaction["resource-uri"], headers=headers, timeout=60)
    for url in (listing.json() or {}).get("exercises", []):
        ex = requests.get(url, headers=headers, timeout=60).json()
        print(f"   start {ex.get('start-time')}  integer id {ex.get('id')}")
    print("   (transaction left uncommitted on purpose: nothing is consumed)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    auth = sub.add_parser("authorize", help="grant v3 access and register the user")
    auth.add_argument("--no-browser", action="store_true")
    sub.add_parser("probe", help="print v3 ids next to v4 ones")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)-7s %(message)s")
    load_dotenv(PROJECT_ROOT / ".env")
    store = TokenStore(TOKEN_FILE)
    try:
        if args.command == "authorize":
            redirect_uri = os.environ.get("POLAR_REDIRECT_URI", DEFAULT_REDIRECT_URI)
            authorize(store, redirect_uri, open_browser=not args.no_browser)
            print(f"v3 token saved to {store.path}.")
        else:
            probe(store)
    except AccessLinkError as exc:
        logging.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
