"""The Polar AccessLink token, kept in the database rather than a file.

    python -m training.polar_token authorize     # grant access in the browser, store the token
    python -m training.polar_token check         # list recent sessions with the stored token
    python -m training.polar_token import FILE   # store a token saved by polar.accesslink

In the database because a deployed app's disk may be wiped (only the volume
holding the database survives) and because Polar rotates the refresh token
at each refresh: the stored token must follow every renewal, wherever it
happens. For the same reason, only one database should hold a live token:
a sync run elsewhere with a copy would rotate it and strand the other.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from polar import accesslink

from .db import connect, now


class DbTokenStore:
    """Drop-in for polar.accesslink.TokenStore."""

    def load(self) -> dict[str, Any] | None:
        with connect() as conn:
            row = conn.execute("SELECT token FROM polar_token WHERE id = 1").fetchone()
        return json.loads(row["token"]) if row else None

    def save(self, token: dict[str, Any]) -> None:
        with connect() as conn:
            conn.execute(
                "INSERT INTO polar_token (id, token, updated_at) VALUES (1, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET token = excluded.token, updated_at = excluded.updated_at",
                (json.dumps(token), now()),
            )

    def __str__(self) -> str:
        return "the database (polar_token)"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["import"]:
        if len(args) != 2:
            sys.exit(__doc__.split("\n\n")[1])
        DbTokenStore().save(json.loads(Path(args[1]).read_text(encoding="utf-8")))
        print(f"token from {args[1]} stored in the database")
        return 0
    return accesslink.main(args, store=DbTokenStore())


if __name__ == "__main__":
    sys.exit(main())
