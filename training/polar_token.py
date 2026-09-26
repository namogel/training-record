"""Each user's Polar AccessLink token, kept in the database rather than a file.

    python -m training.polar_token check NAME [--days N]   # list recent sessions with NAME's token

Users connect Polar from the web app (training.web's /polar pages); this
command only tells whether a stored token still works.

In the database because a deployed app's disk may be wiped (only the volume
holding the database survives) and because Polar rotates the refresh token
at each refresh: the stored token must follow every renewal, wherever it
happens. For the same reason, only one database should hold a live token:
a sync run elsewhere with a copy would rotate it and strand the other.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from typing import Any

from polar import accesslink
from polar.accesslink import AccessLinkError

from .auth import get_user, normalize
from .db import connect, now


class PolarAccountTaken(AccessLinkError):
    """The token is for a Polar account that another user, or this one before, linked."""


class DbTokenStore:
    """A polar.accesslink.TokenStore for one user."""

    def __init__(self, user_id: int) -> None:
        self.user_id = user_id

    def load(self) -> dict[str, Any] | None:
        with connect() as conn:
            row = conn.execute("SELECT token FROM polar_account WHERE user_id = ?", (self.user_id,)).fetchone()
        return json.loads(row["token"]) if row else None

    def save(self, token: dict[str, Any]) -> None:
        """Store a renewed token, or link the user to Polar with a first one.

        A first link starts the history import (imported_from) at tomorrow:
        nothing is in yet. A user already linked keeps their Polar account,
        whose sessions they hold, so a token for another one is refused.
        """
        polar_user = accesslink.polar_user_id(token)
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        with connect() as conn:
            try:
                written = conn.execute(
                    "INSERT INTO polar_account (user_id, polar_user_id, token, imported_from, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT (user_id) DO UPDATE SET token = excluded.token, updated_at = excluded.updated_at"
                    " WHERE polar_account.polar_user_id = excluded.polar_user_id",
                    (self.user_id, polar_user, json.dumps(token), tomorrow, now()),
                ).rowcount
            except sqlite3.IntegrityError:  # polar_user_id is someone else's
                written = 0
        if not written:
            raise PolarAccountTaken(f"Polar account {polar_user} is linked to another user")

    def __str__(self) -> str:
        return f"the database (polar_account of user {self.user_id})"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="List a user's recent Polar sessions with their stored token")
    parser.add_argument("command", choices=["check"])
    parser.add_argument("user", metavar="NAME")
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)

    with connect() as conn:
        user = get_user(conn, username=args.user)
    if user is None:
        sys.exit(f"error: no user named {normalize(args.user)!r}")
    today = dt.date.today()
    try:
        sessions = accesslink.AccessLinkClient(DbTokenStore(user.id)).training_sessions(
            today - dt.timedelta(days=args.days), today + dt.timedelta(days=1)
        )
    except AccessLinkError as exc:
        sys.exit(f"error: {exc}")
    print(f"{len(sessions)} sessions in the last {args.days} days")
    if sessions:
        print("most recent, raw:")
        print(json.dumps(sessions[-1], indent=2, ensure_ascii=False)[:1500])

if __name__ == "__main__":
    main()
