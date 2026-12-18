import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from openhost_system_agent.migrations.base import SystemMigration
from openhost_system_agent.migrations.helpers import stop_app_containers

_DEFAULT_DATA_DIR = "/home/host/.openhost/local_compute_space/persistent_data/openhost"
_APP_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


# The repo-local config of a checkout is written by Git and the router only: the standard
# "core" defaults, "remote.<name>.*", "branch.*", and "submodule.active". Anything else was
# written while the checkout sat in app-writable storage and can make Git run a command, so
# the config is rebuilt from just those entries as the checkout moves to host-only storage.
# Keeping known settings rather than removing known-bad ones means a setting added to Git
# later is dropped too.
_KEPT_CONFIG_PREFIXES = ("core.", "remote.", "branch.", "submodule.")
# Within those, the keys that hold a command. Everything else in these families is data.
_COMMAND_CONFIG_KEYS = frozenset(
    {"core.fsmonitor", "core.gitproxy", "core.sshcommand", "core.pager", "core.editor", "core.askpass"}
)
_COMMAND_CONFIG_SUFFIXES = (".smudge", ".clean", ".process", ".uploadpack", ".receivepack", ".vcs")


def _is_kept(key: str, value: str) -> bool:
    lowered = key.lower()
    if not lowered.startswith(_KEPT_CONFIG_PREFIXES):
        return False
    if lowered in _COMMAND_CONFIG_KEYS or lowered.endswith(_COMMAND_CONFIG_SUFFIXES):
        return False
    # A value starting with "!" is a shell command wherever Git accepts one.
    return not value.startswith("!")


def _reset_local_config(checkout: Path) -> None:
    """Rewrite a checkout's repo-local config, keeping only the settings Git and the router write."""
    listing = subprocess.run(
        ["git", "-C", str(checkout), "config", "--local", "--list"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if listing.returncode != 0:
        # A directory that is not a repository has no config to reset.
        if "inside a git repository" in listing.stderr or "not a git repository" in listing.stderr.lower():
            return
        raise RuntimeError(f"Could not read the Git config of {checkout}: {listing.stderr.strip()}")
    for entry in listing.stdout.splitlines():
        key, _, value = entry.partition("=")
        if not _is_kept(key, value):
            subprocess.run(
                ["git", "-C", str(checkout), "config", "--local", "--unset-all", key],
                check=True,
                capture_output=True,
                timeout=30,
            )


def _move_checkout(source: Path, destination: Path) -> None:
    if source.parent.is_symlink() or source.parent.parent.is_symlink() or source.is_symlink():
        raise RuntimeError(f"Checkout source is a symlink: {source}")
    if destination.is_symlink():
        raise RuntimeError(f"Checkout destination is a symlink: {destination}")
    if source.exists():
        if not source.is_dir() or destination.exists():
            raise RuntimeError(f"Cannot move checkout {source} to {destination}")
        source.rename(destination)
    elif destination.exists() and not destination.is_dir():
        raise RuntimeError(f"Checkout destination is not a directory: {destination}")
    # Also on retries, when rename completed before a previous interruption.
    if destination.exists():
        _reset_local_config(destination)
        for directory in (source.parent, destination.parent):
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                if directory == source.parent:
                    continue  # Scratch storage may have been removed before a retry.
                raise
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def migrate(db_path: Path, temp_root: Path) -> None:
    """Move managed checkouts with the router stopped."""
    if not db_path.exists():
        return
    with closing(sqlite3.connect(db_path, timeout=30)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'apps'").fetchone():
            return
        rows = db.execute("SELECT name, repo_path FROM apps").fetchall()
        pending: list[tuple[str, Path, Path]] = []
        for name, repo_path in rows:
            if not _APP_NAME.fullmatch(name):
                raise RuntimeError(f"Invalid app name: {name!r}")
            source = temp_root / "app_temp_data" / name / "repo"
            destination = temp_root / "app_checkouts" / name
            if repo_path and Path(repo_path) == source:
                pending.append((name, source, destination))
        if not pending:
            return

        # Stop peers too: cross-app data access can retain open checkout handles.
        # Startup recovery restarts apps whose stored status requires them to run.
        container_ids = [row[0] for row in db.execute("SELECT container_id FROM apps WHERE container_id IS NOT NULL")]
        ids = [container_id for container_id in container_ids if container_id]
        stop_app_containers(ids)

        checkout_root = temp_root / "app_checkouts"
        if checkout_root.is_symlink():
            raise RuntimeError(f"Checkout directory is a symlink: {checkout_root}")
        checkout_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        owner = db_path.stat()
        if os.geteuid() == 0:
            os.chown(checkout_root, owner.st_uid, owner.st_gid)

        for name, source, destination in pending:
            _move_checkout(source, destination)
            # A missing source with an existing destination is a retry after rename.
            # If both are missing, retain the missing-checkout recovery behavior.
            db.execute("UPDATE apps SET repo_path = ? WHERE name = ?", (str(destination), name))
            if destination.is_dir():
                # Startup after an interrupted move may have recorded a missing checkout.
                db.execute(
                    "UPDATE apps SET status = 'building', error_message = NULL "
                    "WHERE name = ? AND status = 'error' AND error_message = ?",
                    (name, f"Cannot recover: repo path missing ({source})"),
                )
            db.commit()


class Migration0015HostOnlyAppCheckouts(SystemMigration):
    version = 15

    def up(self) -> None:
        data_dir = Path(os.environ.get("OPENHOST_DATA_DIR", _DEFAULT_DATA_DIR))
        migrate(data_dir / "router.db", data_dir.parent.parent / "temporary_data")
