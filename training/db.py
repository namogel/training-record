"""The Postgres connection.

    python -m training.db init    # create the tables in a new, empty database
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = Path(__file__).with_name("schema.sql")

load_dotenv(PROJECT_ROOT / ".env")

# Deliberately not DATABASE_URL: that generic name is commonly exported in a
# shell for some other project, and would silently win over this project's .env.
DEFAULT_URL = "postgres://training:training@localhost:5433/training_record"


def connect() -> psycopg.Connection:
    """A new connection, in autocommit so each write stands on its own.

    In UTC: TrainingSession.started_local adds the session's offset to
    started_at, which only works if timestamps come back as UTC.
    """
    return psycopg.connect(
        os.environ.get("TRAINING_DATABASE_URL", DEFAULT_URL),
        autocommit=True,
        options="-c TimeZone=UTC",
    )


def init() -> None:
    with connect() as conn:
        conn.execute(SCHEMA.read_text())


if __name__ == "__main__":
    if sys.argv[1:] != ["init"]:
        sys.exit(__doc__)
    init()
