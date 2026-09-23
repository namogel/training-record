"""Users, password hashing and the brute-force throttle.

    python -m training.auth add-user NAME       # prompts for the password
    python -m training.auth set-password NAME

Passwords are hashed with Argon2id at argon2-cffi's defaults (RFC 9106's
low-memory profile: 64 MiB, 3 passes, 4 lanes), so every guess against a
leaked hash costs that much memory, which is what makes GPUs and ASICs
expensive. Hashes whose parameters fall behind the defaults are upgraded at
the next successful login.

Online guessing is throttled on the failures of the last WINDOW: from one IP
(MAX_FAILURES_PER_IP), and against one username from anywhere
(MAX_FAILURES_PER_USER), for guessing spread over many addresses. Throttled
requests are refused before any password check and are not recorded, so an
attacker cannot keep the lock closed by hammering it.
"""

from __future__ import annotations

import datetime as dt
import getpass
import hashlib
import sys
from dataclasses import dataclass

import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from psycopg.rows import class_row

WINDOW = dt.timedelta(minutes=15)
MAX_FAILURES_PER_IP = 10
MAX_FAILURES_PER_USER = 20
HISTORY = dt.timedelta(days=30)  # how long attempts are kept
MIN_PASSWORD_LENGTH = 12
MAX_USERNAME_LENGTH = 150

hasher = PasswordHasher()
# Checked when the username is unknown, so the answer takes as long as for a
# real user and the timing does not tell which usernames exist.
_DUMMY_HASH = hasher.hash("no such user")


class Throttled(Exception):
    """Too many recent failures; retry_after is in seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"too many failed logins, retry in {retry_after} s")
        self.retry_after = retry_after


@dataclass(kw_only=True)
class User:
    id: int
    username: str
    password_hash: str
    created_at: dt.datetime

    @property
    def session_token(self) -> str:
        """Stored in the session cookie: a password change logs every session out."""
        return hashlib.sha256(self.password_hash.encode()).hexdigest()[:32]


def normalize(username: str) -> str:
    return username.strip().lower()[:MAX_USERNAME_LENGTH]


def get_user(conn: psycopg.Connection, *, id: int | None = None, username: str | None = None) -> User | None:
    column, value = ("id", id) if id is not None else ("username", normalize(username or ""))
    with conn.cursor(row_factory=class_row(User)) as cur:
        return cur.execute(f"SELECT * FROM app_user WHERE {column} = %s", (value,)).fetchone()


def _verify(password_hash: str, password: str) -> bool:
    try:
        return hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def authenticate(conn: psycopg.Connection, username: str, password: str, ip: str) -> User | None:
    """The user these credentials belong to, or None. Raises Throttled."""
    username = normalize(username)
    attempt = _record_attempt(conn, username, ip)
    user = get_user(conn, username=username)
    ok = _verify(user.password_hash if user else _DUMMY_HASH, password) and user is not None
    if not ok:
        return None
    conn.execute("UPDATE login_attempt SET succeeded = true WHERE id = %s", (attempt,))
    if hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hasher.hash(password)
        conn.execute("UPDATE app_user SET password_hash = %s WHERE id = %s", (user.password_hash, user.id))
    return user


def _record_attempt(conn: psycopg.Connection, username: str, ip: str) -> int:
    """Check the throttle, then log the attempt as a failure until it succeeds.

    Logged before the password is checked, so attempts in flight count
    against the limits. The advisory locks make check-and-insert atomic per
    IP and per username, so a burst of parallel requests cannot all slip in
    under the limit. Always taken in the same order, so they cannot deadlock.
    """
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"login-ip:{ip}",))
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"login-user:{username}",))
        waits = [
            _wait(conn, "ip", ip, MAX_FAILURES_PER_IP),
            _wait(conn, "username", username, MAX_FAILURES_PER_USER),
        ]
        if max(waits) > 0:
            raise Throttled(max(waits))
        conn.execute("DELETE FROM login_attempt WHERE attempted_at < now() - %s", (HISTORY,))
        return conn.execute(
            "INSERT INTO login_attempt (username, ip) VALUES (%s, %s) RETURNING id", (username, ip)
        ).fetchone()[0]


def _wait(conn: psycopg.Connection, column: str, value: str, limit: int) -> int:
    """Seconds until fewer than `limit` failures remain within the window.

    That is when the limit-th most recent failure leaves the window; 0 when
    there are fewer than `limit` failures to begin with.
    """
    row = conn.execute(
        f"""SELECT ceil(extract(epoch FROM attempted_at + %(window)s - now()))::int
            FROM login_attempt
            WHERE {column} = %(value)s AND NOT succeeded AND attempted_at > now() - %(window)s
            ORDER BY attempted_at DESC OFFSET %(skip)s LIMIT 1""",
        {"window": WINDOW, "value": value, "skip": limit - 1},
    ).fetchone()
    return max(row[0], 1) if row else 0


def set_password(conn: psycopg.Connection, username: str, password: str, *, create: bool) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"the password needs at least {MIN_PASSWORD_LENGTH} characters")
    username = normalize(username)
    if not username:
        raise ValueError("empty username")
    password_hash = hasher.hash(password)
    if create:
        conn.execute(
            "INSERT INTO app_user (username, password_hash) VALUES (%s, %s)", (username, password_hash)
        )
    elif conn.execute(
        "UPDATE app_user SET password_hash = %s WHERE username = %s", (password_hash, username)
    ).rowcount == 0:
        raise ValueError(f"no user named {username!r}")


def main(argv: list[str] | None = None) -> None:
    from .db import connect

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] not in ("add-user", "set-password"):
        sys.exit(__doc__.split("\n\n")[1])
    command, username = args
    password = getpass.getpass("Password: ")
    if getpass.getpass("Again: ") != password:
        sys.exit("error: the passwords differ")
    with connect() as conn:
        try:
            set_password(conn, username, password, create=command == "add-user")
        except (ValueError, psycopg.errors.UniqueViolation) as exc:
            sys.exit(f"error: {exc}")
    print(f"{'created' if command == 'add-user' else 'updated'} {normalize(username)}")


if __name__ == "__main__":
    main()
