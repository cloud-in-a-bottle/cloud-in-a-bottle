"""Give default and seed app installs that failed on the boot-retry row bug a fresh set of attempts.

Before v0.3.5, every boot retry of a failed default or seed app install failed reading database rows by column name
(``tuple indices must be integers or slices, not str``), so an instance whose install failed at /setup used up its
attempts and the app was never installed, even after the fix. Resetting those entries' attempt counts lets the
router retry them. Nothing else produces that error now, so re-running this converges.
"""

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from openhost_system_agent.migrations.base import SystemMigration

_DEFAULT_DATA_DIR = "/home/host/.openhost/local_compute_space/persistent_data/openhost"
SENTINEL_NAME = "default_apps.json"
ROW_ACCESS_ERROR = "tuple indices must be integers or slices, not str"


def _failed_on_row_access(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("status") == "failed"
        and isinstance(entry.get("error"), str)
        and ROW_ACCESS_ERROR in entry["error"]
        and entry.get("attempts") != 0
    )


def migrate(data_dir: Path) -> None:
    """Reset the attempt count of each sentinel entry that failed on the row bug, keeping the file's owner and mode."""
    try:
        directory_fd = os.open(data_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        _migrate_in(directory_fd)
    finally:
        os.close(directory_fd)


def _migrate_in(directory_fd: int) -> None:
    try:
        fd = os.open(SENTINEL_NAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as sentinel_file:
        sentinel_stat = os.fstat(sentinel_file.fileno())
        if not stat.S_ISREG(sentinel_stat.st_mode):
            raise RuntimeError(f"refusing to migrate non-regular default apps sentinel: {SENTINEL_NAME}")
        try:
            state = json.loads(sentinel_file.read())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return  # The router ignores an unreadable sentinel too.
    if not isinstance(state, dict):
        return
    stale = [spec for spec, entry in state.items() if _failed_on_row_access(entry)]
    if not stale:
        return
    for spec in stale:
        state[spec]["attempts"] = 0

    temporary_name = f".{SENTINEL_NAME}.v16.{secrets.token_hex(8)}.tmp"
    temporary_fd = os.open(
        temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd
    )
    try:
        with os.fdopen(temporary_fd, "w", encoding="utf-8") as temporary_file:
            json.dump(state, temporary_file, indent=2, sort_keys=True)
            temporary_file.flush()
            os.fchown(temporary_file.fileno(), sentinel_stat.st_uid, sentinel_stat.st_gid)
            os.fchmod(temporary_file.fileno(), stat.S_IMODE(sentinel_stat.st_mode))
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, SENTINEL_NAME, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        try:
            os.unlink(temporary_name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
    os.fsync(directory_fd)


class Migration0016RetryDefaultAppsFailedOnRowAccess(SystemMigration):
    version = 16

    def up(self) -> None:
        data_dir = Path(os.environ.get("OPENHOST_DATA_DIR", _DEFAULT_DATA_DIR))
        migrate(data_dir)
