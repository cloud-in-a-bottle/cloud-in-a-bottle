from __future__ import annotations

import sqlite3

from compute_space.core.settings_store import delete_setting
from compute_space.core.settings_store import get_setting
from compute_space.core.settings_store import set_setting

SPACE_NAME_KEY = "space_name"
DEFAULT_SPACE_NAME = "My Cloud in a Bottle"
SPACE_NAME_MAX_LEN = 60


def read_space_name(db: sqlite3.Connection) -> str:
    return (get_setting(db, SPACE_NAME_KEY) or "").strip() or DEFAULT_SPACE_NAME


def write_space_name(db: sqlite3.Connection, name: str) -> None:
    """Saves the name; an empty one clears the setting so the default shows again."""
    if name:
        set_setting(db, SPACE_NAME_KEY, name)
    else:
        delete_setting(db, SPACE_NAME_KEY)
