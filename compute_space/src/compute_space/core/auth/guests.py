import hashlib
import json
import secrets
import sqlite3
from datetime import UTC
from datetime import datetime

import attr

from compute_space.core.apps import App


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_invite(db: sqlite3.Connection, name: str, app_ids: list[str], expires_at: datetime) -> tuple[int, str]:
    """Insert an invite for one guest to ``app_ids`` and return its id and raw token. Caller commits."""
    token = secrets.token_urlsafe(32)
    cursor = db.execute(
        "INSERT INTO invites (name, token_hash, app_ids, expires_at) VALUES (?, ?, ?, ?)",
        (name, _hash(token), json.dumps(app_ids), expires_at.isoformat()),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid, token


_OPEN_INVITE = "token_hash = ? AND datetime(expires_at) > datetime(?)"


def is_open_invite(db: sqlite3.Connection, token: str) -> bool:
    query = f"SELECT 1 FROM invites WHERE {_OPEN_INVITE}"
    return db.execute(query, (_hash(token), datetime.now(UTC).isoformat())).fetchone() is not None


def redeem_invite(db: sqlite3.Connection, token: str, username: str, password_hash: str) -> int | None:
    """Turn an open invite into a guest with its apps and return the guest's user_id, or None if it is not open.

    The invite is deleted. Apps removed since it was created are skipped. Raises sqlite3.IntegrityError if the
    username is taken; rolling back then keeps the invite. Caller commits.
    """
    row = db.execute(
        f"DELETE FROM invites WHERE {_OPEN_INVITE} RETURNING app_ids", (_hash(token), datetime.now(UTC).isoformat())
    ).fetchone()
    if row is None:
        return None
    cursor = db.execute(
        "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'guest')", (username, password_hash)
    )
    user_id = cursor.lastrowid
    assert user_id is not None
    db.execute(
        "INSERT INTO guest_apps (user_id, app_id)"
        " SELECT ?, app_id FROM apps WHERE app_id IN (SELECT value FROM json_each(?))",
        (user_id, row["app_ids"]),
    )
    return user_id


def guest_can_access_app(db: sqlite3.Connection, user_id: int, app_id: str) -> bool:
    query = "SELECT 1 FROM guest_apps WHERE user_id = ? AND app_id = ?"
    return db.execute(query, (user_id, app_id)).fetchone() is not None


def guest_apps(db: sqlite3.Connection, user_id: int) -> list[App]:
    rows = db.execute(
        "SELECT a.* FROM guest_apps g JOIN apps a ON a.app_id = g.app_id WHERE g.user_id = ? ORDER BY a.name",
        (user_id,),
    )
    return [App.from_row(r) for r in rows]


@attr.s(auto_attribs=True, frozen=True)
class AppGuest:
    """A guest as the owner sees them on one app's page."""

    user_id: int
    username: str
    assigned: bool


def app_guests(db: sqlite3.Connection, app_id: str) -> list[AppGuest]:
    rows = db.execute(
        """SELECT u.user_id, u.username,
                  EXISTS (SELECT 1 FROM guest_apps WHERE user_id = u.user_id AND app_id = ?) AS assigned
           FROM users u WHERE u.role = 'guest' ORDER BY u.username""",
        (app_id,),
    )
    return [AppGuest(r["user_id"], r["username"], bool(r["assigned"])) for r in rows]


def set_app_guests(db: sqlite3.Connection, app_id: str, user_ids: list[int]) -> None:
    """Replace the guests ``app_id`` is shared with. Caller validates the ids and commits."""
    db.execute("DELETE FROM guest_apps WHERE app_id = ?", (app_id,))
    db.executemany("INSERT INTO guest_apps (user_id, app_id) VALUES (?, ?)", [(u, app_id) for u in user_ids])
