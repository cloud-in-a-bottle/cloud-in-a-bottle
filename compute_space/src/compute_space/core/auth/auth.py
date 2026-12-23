import hashlib
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import attr
import bcrypt

from compute_space.core.auth.scoped_tokens import find_scoped_token
from compute_space.db import get_db

SESSION_TTL_SECONDS = 28 * 24 * 60 * 60  # four weeks
SESSION_COOKIE_NAME = "session_token"

# Lowercase alphanumeric + dots/underscores/hyphens, starting with an alphanumeric.
# Length cap matches Mastodon's 30-char column. Lowercase-only so usernames are safe for subdomains.
OWNER_USERNAME_MAX_LEN = 30
_OWNER_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,29}$")
DEFAULT_OWNER_USERNAME = "owner"


def validate_owner_username(value: str) -> str | None:
    """Return None if valid, else an error string for the setup/settings form."""
    if not value:
        return "Username is required."
    if len(value) > OWNER_USERNAME_MAX_LEN:
        return f"Username must be at most {OWNER_USERNAME_MAX_LEN} characters."
    if not _OWNER_USERNAME_RE.match(value):
        return (
            "Username must start with a lowercase letter or digit and contain only"
            " lowercase letters, digits, `.`, `_` or `-`."
        )
    return None


def read_owner_username(db: sqlite3.Connection) -> str | None:
    """Return the configured owner username, or None if no user exists (pre-setup)."""
    row = db.execute("SELECT username FROM users WHERE role = 'owner'").fetchone()
    if row is None:
        return None
    username: str = row["username"]
    return username or None


def read_owner(db: sqlite3.Connection) -> tuple[int, str]:
    """The owner's user_id and username. The full app only runs after /setup created the owner."""
    row = db.execute("SELECT user_id, username FROM users WHERE role = 'owner'").fetchone()
    assert row is not None, "no owner: the full app runs only after setup"
    return row["user_id"], row["username"]


def update_owner_username(db: sqlite3.Connection, new_username: str) -> None:
    """Replace the owner's username. Caller must validate input and commit.

    Raises ValueError if no user row exists (pre-setup).
    """
    cursor = db.execute(
        "UPDATE users SET username = ? WHERE role = 'owner'",
        (new_username,),
    )
    if cursor.rowcount == 0:
        raise ValueError("No user exists; cannot update username before /setup runs.")


@attr.s(auto_attribs=True, frozen=True)
class AuthenticatedAccessor:
    pass


@attr.s(auto_attribs=True, frozen=True)
class AuthenticatedOwner(AuthenticatedAccessor):
    user_id: int
    username: str


@attr.s(auto_attribs=True, frozen=True)
class AuthenticatedGuest(AuthenticatedAccessor):
    """A guest, who signed up through an invite. Not an owner: may only use the apps shared with them."""

    user_id: int
    username: str


@attr.s(auto_attribs=True, frozen=True)
class AuthenticatedAPIKey(AuthenticatedAccessor):
    # TODO: fill this out with permissions etc
    pass


@attr.s(auto_attribs=True, frozen=True)
class AuthenticatedApp(AuthenticatedAccessor):
    app_id: str


@attr.s(auto_attribs=True, frozen=True)
class AuthenticatedScopedToken(AuthenticatedAccessor):
    """An API token limited to chosen services. Not an owner."""

    token_id: str


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_password_session(username: str | None, password: str) -> str | None:
    """Check the password of ``username``, or the owner's if None, and commit a session using a worker-owned
    connection."""
    with closing(get_db()) as db, db:
        if username is None:
            row = db.execute("SELECT user_id, password_hash FROM users WHERE role = 'owner'").fetchone()
        else:
            row = db.execute("SELECT user_id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
        if row is None or not bcrypt.checkpw(password.encode(), row["password_hash"].encode()):
            return None
        # Hashing runs before taking the write lock. Recheck the password version under it.
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT password_hash FROM users WHERE user_id = ?", (row["user_id"],)).fetchone()
        if current is not None and current["password_hash"] == row["password_hash"]:
            return create_session(int(row["user_id"]), db)
    return None


def create_session(user_id: int, db: sqlite3.Connection) -> str:
    now = datetime.now(UTC)
    # Sweep expired tokens
    db.execute("DELETE FROM sessions WHERE datetime(expires_at) < datetime(?)", (now.isoformat(),))
    token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=SESSION_TTL_SECONDS)
    db.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
        (_hash(token), user_id, expires_at.isoformat()),
    )
    return token


def revoke_session(token: str, db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))


def validate_session_token(token: str, db: sqlite3.Connection) -> AuthenticatedOwner | AuthenticatedGuest | None:
    token_hash = _hash(token)
    query = """
        SELECT u.user_id, u.username, u.role, s.expires_at
        FROM sessions s JOIN users u ON u.user_id = s.user_id
        WHERE s.token_hash = ?"""
    if row := db.execute(query, (token_hash,)).fetchone():
        if datetime.fromisoformat(row["expires_at"]) >= datetime.now(UTC):
            if row["role"] == "guest":
                return AuthenticatedGuest(user_id=row["user_id"], username=row["username"])
            return AuthenticatedOwner(user_id=row["user_id"], username=row["username"])
    return None


def validate_api_token(token: str, db: sqlite3.Connection) -> AuthenticatedAPIKey | None:
    token_hash = _hash(token)

    if row := db.execute(
        "SELECT name, expires_at FROM api_tokens WHERE token_hash = ?",
        (token_hash,),
    ).fetchone():
        # NULL / empty expires_at means "never expires" — created via the
        # "never" option in /api/tokens.  Anything else is parsed and
        # compared.
        expires_at = row["expires_at"]
        if not expires_at:
            return AuthenticatedAPIKey()
        if datetime.fromisoformat(expires_at) >= datetime.now(UTC):
            return AuthenticatedAPIKey()
    return None


def validate_app_token(token: str, db: sqlite3.Connection) -> AuthenticatedApp | None:
    token_hash = _hash(token)
    query = """
        SELECT apps.app_id, apps.name
        FROM app_tokens JOIN apps ON apps.app_id = app_tokens.app_id
        WHERE app_tokens.token_hash = ?"""
    if row := db.execute(query, (token_hash,)).fetchone():
        return AuthenticatedApp(app_id=row["app_id"])
    return None


def validate_scoped_token(token: str, db: sqlite3.Connection) -> AuthenticatedScopedToken | None:
    token_id = find_scoped_token(token, db)
    return AuthenticatedScopedToken(token_id) if token_id is not None else None


def is_openhost_credential(token: str, db: sqlite3.Connection) -> bool:
    """True iff ``token`` is an API, scoped, app, or session token this router would accept."""
    return (
        validate_api_token(token, db) is not None
        or validate_scoped_token(token, db) is not None
        or validate_app_token(token, db) is not None
        or validate_session_token(token, db) is not None
    )
