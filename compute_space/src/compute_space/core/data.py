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


def rmtree_with_sudo_fallback(path: str, *, raise_on_failure: bool = False) -> None:
    """Remove a directory tree, falling back to ``sudo -n rm -rf``.

    The fast path is ``shutil.rmtree`` with an onexc hook that chmods
    read-only entries (git-clone artefacts) and retries.  The sudo
    fallback relies on the NOPASSWD sudoers rule installed by ansible.

    With ``raise_on_failure=False`` both stages log and swallow errors
    so cleanup failures can't block the deprovision flow.  With
    ``raise_on_failure=True`` the error re-raises.
    """
    if not os.path.exists(path):
        return

    def _make_writable_and_retry(func, err_path, _exc):  # type: ignore[no-untyped-def]
        # Unlinking a file needs write perms on the parent directory, not
        # the file itself — so chmod both.  Git clones leave read-only
        # dirs as well as read-only files.
        os.chmod(err_path, stat.S_IRWXU)
        parent = os.path.dirname(err_path)
        if parent and parent != err_path:
            try:
                os.chmod(parent, stat.S_IRWXU)
            except OSError:
                pass
        func(err_path)

    try:
        shutil.rmtree(path, onexc=_make_writable_and_retry)
        return
    except OSError as rmtree_err:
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

    ``rmtree`` and the sudo fallback both resolve a path from its root again, so they
    cannot be pointed at a directory that was checked a moment earlier.  The directory
    is pinned by descriptor instead (refusing symlinks at any level) and everything
    below it is unlinked relative to that descriptor, so a symlink swapped into the path
    after the open is never looked at.  Symlinks found inside the directory are unlinked,
    not followed.  A missing directory is not an error.
    """
    try:
        with log_dir_fd(log_dir) as log_fd:
            _rmtree_fd(log_fd)
            os.rmdir(log_dir)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("Could not remove log directory {}: {}", log_dir, e)


def _rmtree_fd(dir_fd: int) -> None:
    """Recursively unlink everything inside the directory open as ``dir_fd``."""
    for name in os.listdir(dir_fd):
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            except OSError:
                os.unlink(name, dir_fd=dir_fd)
                continue
            try:
                _rmtree_fd(child)
                os.rmdir(name, dir_fd=dir_fd)
            finally:
                os.close(child)
        else:
            os.unlink(name, dir_fd=dir_fd)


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
