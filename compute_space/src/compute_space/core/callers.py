"""Who can call a service: an installed app, or a scoped API token. Both are identified by an id and hold grants."""

import sqlite3

from compute_space.core.auth.scoped_tokens import find_token_id_by_consumer_name
from compute_space.core.auth.scoped_tokens import is_token_id
from compute_space.core.auth.scoped_tokens import token_consumer_name


def caller_name(caller_id: str, db: sqlite3.Connection) -> str | None:
    """The name providers see, or None if there is no such caller."""
    if is_token_id(caller_id):
        return token_consumer_name(caller_id, db)
    row = db.execute("SELECT name FROM apps WHERE app_id = ?", (caller_id,)).fetchone()
    return str(row["name"]) if row is not None else None


def find_caller_id_by_name(name: str, db: sqlite3.Connection) -> str | None:
    row = db.execute("SELECT app_id FROM apps WHERE name = ?", (name,)).fetchone()
    return str(row["app_id"]) if row is not None else find_token_id_by_consumer_name(name, db)
