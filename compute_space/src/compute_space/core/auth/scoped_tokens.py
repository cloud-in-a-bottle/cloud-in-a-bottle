"""API tokens that act like an app: they call services with their own grants, and never act as the owner."""

import hashlib
import secrets
import sqlite3
from datetime import UTC
from datetime import datetime

import attr

from compute_space.core.app_id import is_valid_app_name
from compute_space.core.app_id import new_app_id

# Neither character is allowed where it would clash: app ids have no underscore, and app names have no colon.
_TOKEN_ID_PREFIX = "token_"
_CONSUMER_NAME_PREFIX = "token:"


@attr.s(auto_attribs=True, frozen=True)
class ScopedToken:
    token_id: str
    name: str
    services: list[str]
    expires_at: str | None
    created_at: str
    expired: bool


def is_token_id(consumer_id: str) -> bool:
    return consumer_id.startswith(_TOKEN_ID_PREFIX)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_scoped_token(
    db: sqlite3.Connection, name: str, services: list[str], expires_at: datetime | None
) -> tuple[str, str]:
    """Insert a token and return its id and raw value. Caller commits.

    Raises ValueError for an invalid name, or sqlite3.IntegrityError if it is taken."""
    if not is_valid_app_name(name):
        raise ValueError("Token name must be lowercase letters, digits and interior hyphens")
    token_id, token = _TOKEN_ID_PREFIX + new_app_id(), secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO scoped_tokens (token_id, name, token_hash, expires_at) VALUES (?, ?, ?, ?)",
        (token_id, name, _hash(token), expires_at.isoformat() if expires_at else None),
    )
    db.executemany(
        "INSERT INTO token_services (token_id, service_url) VALUES (?, ?)",
        [(token_id, s) for s in sorted(set(services))],
    )
    return token_id, token


def list_scoped_tokens(db: sqlite3.Connection) -> list[ScopedToken]:
    rows = db.execute("SELECT * FROM scoped_tokens ORDER BY created_at DESC, name").fetchall()
    return [
        ScopedToken(
            token_id=r["token_id"],
            name=r["name"],
            services=token_services(r["token_id"], db),
            expires_at=r["expires_at"],
            created_at=r["created_at"],
            expired=_is_expired(r["expires_at"]),
        )
        for r in rows
    ]


def find_scoped_token(token: str, db: sqlite3.Connection) -> str | None:
    """The id of an unexpired scoped token."""
    row = db.execute("SELECT token_id, expires_at FROM scoped_tokens WHERE token_hash = ?", (_hash(token),)).fetchone()
    return str(row["token_id"]) if row is not None and not _is_expired(row["expires_at"]) else None


def _is_expired(expires_at: str | None) -> bool:
    return expires_at is not None and datetime.fromisoformat(expires_at) <= datetime.now(UTC)


def token_services(token_id: str, db: sqlite3.Connection) -> list[str]:
    rows = db.execute("SELECT service_url FROM token_services WHERE token_id = ? ORDER BY service_url", (token_id,))
    return [r["service_url"] for r in rows]


def token_consumer_name(token_id: str, db: sqlite3.Connection) -> str | None:
    """The name a provider sees for this token."""
    row = db.execute("SELECT name FROM scoped_tokens WHERE token_id = ?", (token_id,)).fetchone()
    return _CONSUMER_NAME_PREFIX + row["name"] if row is not None else None


def find_token_id_by_consumer_name(consumer_name: str, db: sqlite3.Connection) -> str | None:
    if not consumer_name.startswith(_CONSUMER_NAME_PREFIX):
        return None
    name = consumer_name.removeprefix(_CONSUMER_NAME_PREFIX)
    row = db.execute("SELECT token_id FROM scoped_tokens WHERE name = ?", (name,)).fetchone()
    return str(row["token_id"]) if row is not None else None
