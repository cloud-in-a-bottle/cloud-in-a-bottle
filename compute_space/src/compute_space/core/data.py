from __future__ import annotations

import os
import secrets as secrets_mod
import shutil
import stat
import subprocess

from compute_space.core.app_checkouts import app_checkout_dir
from compute_space.core.containers import ROUTER_GATEWAY_HOST
from compute_space.core.containers import ROUTER_LOOPBACK_HOST
from compute_space.core.containers import app_data_dir
from compute_space.core.containers import app_log_dir
from compute_space.core.containers import app_temp_data_dir
from compute_space.core.containers import log_dir_fd
from compute_space.core.logging import logger
from compute_space.core.manifest import AppManifest


def rmtree_with_sudo_fallback(path: str, *, raise_on_failure: bool = False, allow_sudo_fallback: bool = True) -> None:
    """Remove a directory tree, falling back to ``sudo -n rm -rf``.

    The fast path is ``shutil.rmtree`` with an onexc hook that chmods
    read-only entries (git-clone artefacts) and retries.  The sudo
    fallback relies on the NOPASSWD sudoers rule installed by ansible.

    With ``raise_on_failure=False`` both stages log and swallow errors
    so cleanup failures can't block the deprovision flow.  With
    ``raise_on_failure=True`` the error re-raises.

    ``allow_sudo_fallback=False`` leaves out the fallback, for a ``path``
    that only means something to this process (such as one through an
    open descriptor): the fallback runs in another process that cannot
    see it, and ``rm -f`` would report success over a path it never found.
    """
    if not os.path.exists(path):
        return

    def _make_writable_and_retry(func, err_path, _exc):  # type: ignore[no-untyped-def]
        # Unlinking an entry needs write permission on the directory holding it; emptying a
        # directory needs it on the directory itself.  Git clones leave read-only directories
        # as well as read-only files.  The entry is never followed: changing the mode of what
        # a symlink points at would change an unrelated file, so only an entry that is not a
        # symlink has its own mode changed, and then only for the directories shutil opens.
        parent = os.path.dirname(err_path)
        if parent and parent != err_path:
            try:
                os.chmod(parent, stat.S_IRWXU)
            except OSError:
                pass
        if func is os.open:
            # Emptying a directory rather than removing an entry: shutil has already given up
            # on this directory by the time the hook runs, and a hook that returns leaves it
            # and everything in it behind. Returning is therefore not a retry; the error is
            # raised so that the caller's sudo fallback can remove the tree instead.
            #
            # Only a real directory has its mode changed. A symlink there is not followed, and
            # is not chmodded either: chmod without following a link is not supported everywhere,
            # and where it is not, it raises something other than an OSError, which would
            # escape the caller.
            try:
                info = os.lstat(err_path)
            except OSError:
                info = None
            if info is not None and stat.S_ISDIR(info.st_mode):
                os.chmod(err_path, stat.S_IRWXU)
            raise _exc
        func(err_path)

    try:
        shutil.rmtree(path, onexc=_make_writable_and_retry)
        return
    except OSError as rmtree_err:
        if not allow_sudo_fallback:
            if raise_on_failure:
                raise
            logger.warning("Could not remove data dir {}: {}", path, rmtree_err)
            return
        logger.warning(
            "rmtree failed on {} ({}), falling back to sudo rm -rf",
            path,
            rmtree_err,
        )

    try:
        subprocess.run(
            ["sudo", "-n", "rm", "-rf", path],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except subprocess.CalledProcessError as sudo_err:
        # Surface captured stderr so the operator sees 'sudo: a password
        # is required' etc. without re-running the command by hand.
        stderr = (sudo_err.stderr or b"").decode("utf-8", errors="replace").strip()
        logger.warning(
            "Failed to clean data dir {} via sudo (exit {}): {}",
            path,
            sudo_err.returncode,
            stderr or "<no stderr>",
        )
        if raise_on_failure:
            raise
    except (subprocess.TimeoutExpired, OSError) as sudo_err:
        logger.warning("Failed to clean data dir {} via sudo: {}", path, sudo_err)
        if raise_on_failure:
            raise


def make_data_dirs_and_env_vars(
    app_id: str,
    app_name: str,
    manifest: AppManifest,
    data_dir: str,
    temp_data_dir: str,
    archive_dir: str,
    my_openhost_redirect_domain: str,
    zone_domain: str,
    router_public_url: str,
    port: int,
    owner_username: str,
) -> dict[str, str]:
    """Idempotently create app data directories and return fresh environment variables.

    By default, apps receive a permanent data directory (app_data defaults
    to True). Additional storage tiers must be explicitly requested via
    app_temp_data, app_archive, or access_all_app_data.
    SQLite entries also implicitly enable app_data.

    Existing directories and their contents are preserved. Each call returns
    newly assembled environment variables, including a newly generated app token.
    """
    host_app_data_dir = app_data_dir(data_dir, app_name)
    app_temp_dir = app_temp_data_dir(temp_data_dir, app_name)
    app_archive_dir = os.path.join(archive_dir, app_name)
    env_vars = {}

    # Determine if permanent data dir is needed:
    # app_data defaults true; also enabled by sqlite entries or cross-app access.
    wants_all_app_data = manifest.access_all_app_data
    needs_app_data = manifest.app_data or manifest.sqlite_dbs or wants_all_app_data

    if needs_app_data:
        os.makedirs(host_app_data_dir, exist_ok=True)
        env_vars["OPENHOST_APP_DATA_DIR"] = host_app_data_dir

        sqlite_dir = os.path.join(host_app_data_dir, "sqlite")
        if manifest.sqlite_dbs:
            os.makedirs(sqlite_dir, exist_ok=True)
        for db_name in manifest.sqlite_dbs:
            db_path = os.path.join(sqlite_dir, f"{db_name}.db")
            # Don't create the file — let the app create it so its init logic
            # (e.g. "if not exists: create tables") triggers correctly.
            env_key = f"OPENHOST_SQLITE_{db_name}"
            env_vars[env_key] = db_path
            upper_key = f"OPENHOST_SQLITE_{db_name.upper()}"
            if upper_key != env_key:
                env_vars[upper_key] = db_path

    if manifest.app_temp_data or wants_all_app_data:
        os.makedirs(app_temp_dir, exist_ok=True)
        env_vars["OPENHOST_APP_TEMP_DIR"] = app_temp_dir

    archive_available = os.path.isdir(archive_dir)
    if manifest.app_archive:
        # Do NOT auto-mkdir a missing archive_dir: a local path created
        # here would be shadowed once the JuiceFS mount lands, silently
        # losing whatever apps wrote in the meantime.  Fail loudly.
        if not archive_available:
            raise RuntimeError(
                f"archive_dir {archive_dir!r} does not exist or is not a "
                f"directory.  If the S3 backend is configured, check "
                f"that ``juicefs-mount`` is healthy; otherwise check "
                f"that ``Config.make_all_dirs()`` ran on startup."
            )
        os.makedirs(app_archive_dir, exist_ok=True)
        env_vars["OPENHOST_APP_ARCHIVE_DIR"] = app_archive_dir
    elif wants_all_app_data and archive_available:
        # Cross-app access is permissive — skip the archive mount when
        # the tier isn't configured rather than refusing to provision.
        os.makedirs(app_archive_dir, exist_ok=True)
        env_vars["OPENHOST_APP_ARCHIVE_DIR"] = app_archive_dir

    # Always create temp dir for logs even if
    # the app doesn't get access to it
    os.makedirs(app_temp_dir, exist_ok=True)

    env_vars["OPENHOST_APP_NAME"] = app_name
    env_vars["OPENHOST_APP_ID"] = app_id

    # Generate app token for cross-app service calls
    env_vars["OPENHOST_APP_TOKEN"] = secrets_mod.token_urlsafe(32)

    if manifest.network_host:
        # network_host containers share the host's network namespace, so
        # localhost IS the host.  host.containers.internal doesn't exist.
        env_vars["OPENHOST_ROUTER_URL"] = f"http://{ROUTER_LOOPBACK_HOST}:{port}"
    else:
        # Pasta containers: 127.0.0.1 is the container itself, not the host.
        # host.containers.internal (podman's host-gateway alias) reaches the host.
        env_vars["OPENHOST_ROUTER_URL"] = f"http://{ROUTER_GATEWAY_HOST}:{port}"

    # Zone identity info so apps can build federated auth flows
    env_vars["OPENHOST_ZONE_DOMAIN"] = zone_domain

    # Public router URL, for browser-side service calls from app JS, so apps needn't assume the router is at the zone
    # domain.
    env_vars["OPENHOST_ROUTER_PUBLIC_URL"] = router_public_url

    env_vars["OPENHOST_MY_REDIRECT_DOMAIN"] = my_openhost_redirect_domain

    env_vars["OPENHOST_OWNER_USERNAME"] = owner_username

    return env_vars


def remove_router_log_dir(log_dir: str) -> None:
    """Delete an app's router log directory without following a symlink in its path.

    ``rmtree`` resolves a path from its root again, so it cannot be handed the log
    directory's own path: a symlink swapped in after a check would be followed.  The log
    parent is pinned by descriptor instead (refusing symlinks at any level) and the
    removal is given a path through that descriptor, ``/proc/self/fd/<n>/<app>``, whose
    last part is looked up inside the pinned directory.  No name above the app's own
    directory is resolved again.  A symlink in place of the app's directory is refused
    rather than followed, so nothing outside the log parent can be removed.  A missing
    directory is not an error.

    There is no privileged fallback here, because a path through a descriptor means
    nothing to another process.  Something the router cannot remove itself is reported
    and left in place rather than assumed removed.
    """
    parent, name = os.path.split(log_dir)
    try:
        with log_dir_fd(parent) as parent_fd:
            if _is_symlink_at(parent_fd, name):
                raise OSError(f"Refusing to remove {log_dir}: it is a symlink")
            rmtree_with_sudo_fallback(
                os.path.join(f"/proc/self/fd/{parent_fd}", name),
                allow_sudo_fallback=False,  # the pinned path means nothing to another process
            )
    except FileNotFoundError:
        return  # the parent or the app's directory is already gone
    except (OSError, ValueError) as e:
        # ValueError is a path the walk refuses, such as one containing "..". The data root
        # is checked for that when directories are created, so this is not expected; it is
        # reported rather than raised, so removing an app does not stop halfway through.
        logger.warning("Could not remove log directory {}: {}", log_dir, e)


def _is_symlink_at(dir_fd: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False


def deprovision_temp_data(app_name: str, temp_data_dir: str) -> None:
    """Remove the app's checkout, router logs and temp dir. Persistent data is not touched."""
    rmtree_with_sudo_fallback(os.path.join(temp_data_dir, "app_temp_data", app_name))
    remove_router_log_dir(app_log_dir(app_name, temp_data_dir))
    rmtree_with_sudo_fallback(app_checkout_dir(temp_data_dir, app_name))


def deprovision_data(
    app_name: str,
    data_dir: str,
    temp_data_dir: str,
    archive_dir: str,
) -> None:
    """Remove all data for an app from persistent, archive, and temp disks."""
    rmtree_with_sudo_fallback(os.path.join(data_dir, "app_data", app_name))
    rmtree_with_sudo_fallback(os.path.join(archive_dir, app_name))
    deprovision_temp_data(app_name, temp_data_dir)
