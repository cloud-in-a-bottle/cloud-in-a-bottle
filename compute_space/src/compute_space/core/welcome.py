import sqlite3

from compute_space.core.settings_store import get_setting
from compute_space.core.settings_store import set_setting

# The owner dismissed the dashboard's welcome panel. Per instance, not per browser: it is one owner's space.
WELCOME_DISMISSED_KEY = "welcome_dismissed"


def read_welcome_dismissed(db: sqlite3.Connection) -> bool:
    return get_setting(db, WELCOME_DISMISSED_KEY) == "1"


def write_welcome_dismissed(db: sqlite3.Connection) -> None:
    set_setting(db, WELCOME_DISMISSED_KEY, "1")
