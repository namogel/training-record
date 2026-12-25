"""The sessions flagged as competitions: their details and their results file.

A row in training_competition is the flag, with that day's ranking and file. It
points at a row in competition, the name and website, which the sessions of
different years share. The file is kept in the database, so backups and the
Fly volume cover it like the rest.
"""

from __future__ import annotations

import sqlite3
from typing import Any
from urllib.parse import urlsplit

from .db import now, transaction

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT = 200
MAX_URL = 2000

# Everything but the file itself, which only competition_file reads.
_SELECT = (
    "SELECT c.session_id, c.competition_id, k.name, k.url, c.ranking, c.file_name, c.file_type, c.file_uploaded_at"
    " FROM training_competition c LEFT JOIN competition k ON k.id = c.competition_id"
)
_OWNED = "session_id IN (SELECT id FROM training_trainingsession WHERE id = ? AND user_id = ?)"


class InvalidCompetition(ValueError):
    """What the user sent cannot be stored; the message, in French, is for them."""


def _as_dict(row: sqlite3.Row) -> dict:
    """A competition for the browser."""
    file = None
    if row["file_type"]:
        file = {
            "name": row["file_name"],
            "type": row["file_type"],
            # Changes with the file, so a replaced one is not shown from the cache.
            "version": int(row["file_uploaded_at"].timestamp() * 1000),
        }
    return {
        "competition": row["competition_id"],
        "name": row["name"] or "",
        "url": row["url"] or "",
        "ranking": row["ranking"],
        "file": file,
    }


def competitions(conn: sqlite3.Connection, user_id: int) -> dict[int, dict]:
    """The user's competitions by session id."""
    rows = conn.execute(
        f"{_SELECT} JOIN training_trainingsession s ON s.id = c.session_id WHERE s.user_id = ?",
        (user_id,),
    )
    return {row["session_id"]: _as_dict(row) for row in rows}


def competition(conn: sqlite3.Connection, user_id: int, session_id: int) -> dict | None:
    row = conn.execute(f"{_SELECT} WHERE c.{_OWNED}", (session_id, user_id)).fetchone()
    return _as_dict(row) if row else None


def flag(conn: sqlite3.Connection, user_id: int, session_id: int) -> None:
    """Make the session a competition; one that already is keeps its details."""
    conn.execute(
        "INSERT INTO training_competition (session_id, updated_at)"
        " SELECT id, ? FROM training_trainingsession WHERE id = ? AND user_id = ?"
        " ON CONFLICT (session_id) DO NOTHING",
        (now(), session_id, user_id),
    )


def unflag(conn: sqlite3.Connection, user_id: int, session_id: int) -> None:
    """Back to a plain session: its ranking and file are deleted, and the
    competition too unless another session shares it."""
    with transaction(conn):
        conn.execute(f"DELETE FROM training_competition WHERE {_OWNED}", (session_id, user_id))
        _delete_unused(conn, user_id)


def save_details(conn: sqlite3.Connection, user_id: int, session_id: int, values: dict[str, Any]) -> None:
    """Save the session's ranking, and which competition it was, by name: one
    the user already has, or a new one. The website is the competition's, so
    it changes for every session sharing it."""
    name, url, ranking = _text(values.get("name")), _web_url(values.get("url")), _text(values.get("ranking"))
    if url and not name:
        raise InvalidCompetition("Donnez un nom à la compétition pour enregistrer son site.")
    with transaction(conn):
        current = competition(conn, user_id, session_id)
        if current is None:
            return
        competition_id = _named(conn, user_id, name, current["competition"]) if name else None
        if competition_id is not None:
            conn.execute("UPDATE competition SET url = ?, updated_at = ? WHERE id = ?", (url, now(), competition_id))
        conn.execute(
            "UPDATE training_competition SET competition_id = ?, ranking = ?, updated_at = ? WHERE session_id = ?",
            (competition_id, ranking, now(), session_id),
        )
        _delete_unused(conn, user_id)


def save_competition(
    conn: sqlite3.Connection, user_id: int, competition_id: int, values: dict[str, Any]
) -> dict | None:
    """Save the competition's name and website, for all its sessions. If
    another one has that name, the sessions join it instead: it keeps its
    website, unless it has none or this one's was just changed. Returns the
    competition they are now in; None if the user has no such competition."""
    name, url = _text(values.get("name")), _web_url(values.get("url"))
    if not name:
        raise InvalidCompetition("Donnez un nom à la compétition.")
    with transaction(conn):
        current = conn.execute(
            "SELECT url FROM competition WHERE id = ? AND user_id = ?", (competition_id, user_id)
        ).fetchone()
        if current is None:
            return None
        target = _find(conn, user_id, name)
        if target is None or target["id"] == competition_id:
            target_id = competition_id
        else:
            target_id, name = target["id"], target["name"]
            if not url or url == current["url"]:
                url = target["url"] or url
        conn.execute(
            "UPDATE competition SET name = ?, url = ?, updated_at = ? WHERE id = ?", (name, url, now(), target_id)
        )
        # Dated too, so that fly_export and fly_import take the sessions to the new name.
        conn.execute(
            "UPDATE training_competition SET competition_id = ?, updated_at = ? WHERE competition_id = ?",
            (target_id, now(), competition_id),
        )
        _delete_unused(conn, user_id)
    return {"competition": target_id, "name": name, "url": url}


def _find(conn: sqlite3.Connection, user_id: int, name: str) -> sqlite3.Row | None:
    """The user's competition of this name, whatever the case."""
    # Compared here: SQLite only ignores the case of unaccented letters.
    for row in conn.execute("SELECT id, name, url FROM competition WHERE user_id = ?", (user_id,)).fetchall():
        if row["name"].casefold() == name.casefold():
            return row
    return None


def _named(conn: sqlite3.Connection, user_id: int, name: str, current_id: int | None) -> int:
    """The user's competition of this name, whatever the case, created if there is none."""
    row = _find(conn, user_id, name)
    if row:
        if row["id"] == current_id:  # its own name again: the case may be a correction
            conn.execute("UPDATE competition SET name = ? WHERE id = ?", (name, current_id))
        return row["id"]
    return conn.execute(
        "INSERT INTO competition (user_id, name, updated_at) VALUES (?, ?, ?)", (user_id, name, now())
    ).lastrowid


def _delete_unused(conn: sqlite3.Connection, user_id: int) -> None:
    """So that a misspelt name, once corrected, does not stay among the choices."""
    conn.execute(
        "DELETE FROM competition WHERE user_id = ? AND id NOT IN"
        " (SELECT competition_id FROM training_competition WHERE competition_id IS NOT NULL)",
        (user_id,),
    )


def save_file(conn: sqlite3.Connection, user_id: int, session_id: int, name: str, content: bytes) -> None:
    """Store the results file, in place of the previous one."""
    if len(content) > MAX_FILE_BYTES:
        raise InvalidCompetition(f"Le fichier dépasse {MAX_FILE_BYTES // 1024 ** 2} Mo.")
    file_type = _file_type(content)
    if file_type is None:
        raise InvalidCompetition("Seuls les PDF et les images JPEG, PNG, WebP ou GIF sont acceptés.")
    uploaded_at = now()
    conn.execute(
        "UPDATE training_competition SET file_name = ?, file_type = ?, file_uploaded_at = ?, file = ?,"
        f" updated_at = ? WHERE {_OWNED}",
        (name[-MAX_TEXT:] or "resultats", file_type, uploaded_at, content, uploaded_at, session_id, user_id),
    )


def delete_file(conn: sqlite3.Connection, user_id: int, session_id: int) -> None:
    conn.execute(
        "UPDATE training_competition SET file_name = NULL, file_type = NULL, file_uploaded_at = NULL,"
        f" file = NULL, updated_at = ? WHERE {_OWNED}",
        (now(), session_id, user_id),
    )


def competition_file(conn: sqlite3.Connection, user_id: int, session_id: int) -> tuple[str, str, bytes] | None:
    """The results file's name, type and content."""
    row = conn.execute(
        f"SELECT file_name, file_type, file FROM training_competition WHERE file IS NOT NULL AND {_OWNED}",
        (session_id, user_id),
    ).fetchone()
    return tuple(row) if row else None


def _text(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if len(text) > MAX_TEXT:
        raise InvalidCompetition(f"Le nom et le classement sont limités à {MAX_TEXT} caractères.")
    return text


def _web_url(value: Any) -> str:
    """A web address, https:// added if it has no scheme. Nothing else gets
    through: the page makes a link of it, and a javascript: one would run."""
    url = value.strip() if isinstance(value, str) else ""
    if not url:
        return ""
    if "://" not in url:
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        parts.port  # raises when it is not a number
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid or len(url) > MAX_URL or any(c.isspace() for c in url):
        raise InvalidCompetition("L'adresse du site n'est pas valide.")
    return url


def _file_type(content: bytes) -> str | None:
    """From the content's first bytes: the name and type the browser sends
    prove nothing, and the file is served back with this type."""
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None
