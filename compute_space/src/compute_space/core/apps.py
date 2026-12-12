import asyncio
import enum
import hashlib
import json
import os
import shutil
import sqlite3
import string
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn
from urllib.parse import unquote

import attr
import httpx

import compute_space.core.storage as storage
from compute_space.config import Config
from compute_space.core import archive_backend
from compute_space.core.app_checkouts import app_checkout_dir
from compute_space.core.app_id import is_valid_app_name
from compute_space.core.app_id import new_app_id
from compute_space.core.app_update_review import UpdateReview
from compute_space.core.app_update_review import pending_update_review
from compute_space.core.auth.auth import DEFAULT_OWNER_USERNAME
from compute_space.core.auth.auth import read_owner_username
from compute_space.core.auth.permissions_v2 import grant_permission_v2
from compute_space.core.containers import BUILD_CACHE_CORRUPT_MARKER
from compute_space.core.containers import app_image_tag
from compute_space.core.containers import build_image
from compute_space.core.containers import is_container_running
from compute_space.core.containers import remove_image
from compute_space.core.containers import run_container
from compute_space.core.containers import stop_app_process
from compute_space.core.containers import stop_container
from compute_space.core.data import deprovision_data
from compute_space.core.data import deprovision_temp_data
from compute_space.core.data import make_data_dirs_and_env_vars
from compute_space.core.data import rmtree_with_sudo_fallback
from compute_space.core.domains import PRIMARY_DOMAIN_RESTART_MARKER
from compute_space.core.domains import Domain
from compute_space.core.domains import primary_domain
from compute_space.core.git_ops import CloneFailed
from compute_space.core.git_ops import clone_repo
from compute_space.core.git_ops import get_head_sha
from compute_space.core.git_ops import github_token_git_config
from compute_space.core.git_ops import inject_github_token_in_url
from compute_space.core.git_ops import is_github_repo_url
from compute_space.core.git_ops import is_ssh_url
from compute_space.core.git_ops import parse_repo_url
from compute_space.core.git_ops import reset_hard
from compute_space.core.logging import logger
from compute_space.core.manifest import AppLink
from compute_space.core.manifest import AppManifest
from compute_space.core.manifest import PermissionGrant
from compute_space.core.manifest import PortMapping
from compute_space.core.manifest import find_manifest_path
from compute_space.core.manifest import parse_manifest
from compute_space.core.manifest import parse_manifest_from_string
from compute_space.core.oauth import OAuthRequired
from compute_space.core.oauth import get_oauth_token
from compute_space.core.ports import allocate_port
from compute_space.core.ports import resolve_port_mappings
from compute_space.core.prebuilt_image import PULL_RETRY_DELAYS_SECONDS
from compute_space.core.prebuilt_image import ImageUnavailableError
from compute_space.core.prebuilt_image import ImageVerificationError
from compute_space.core.prebuilt_image import pull_prebuilt_image
from compute_space.core.releases import ReleaseError
from compute_space.core.releases import checkout_newest_release
from compute_space.core.releases import follows_releases
from compute_space.core.service_interface.services import register_services_provided_by_app
from compute_space.db import get_db
from openhost_system_agent.git_commands import git_command

_MAX_PUBLIC_PATH_CHECKS = 8
# Whitelist of printable ASCII path characters. Control characters are excluded, as is
# backslash, which some backends treat as a path separator. Strict UTF-8
# decoding also permits non-ASCII characters, so public paths can contain Unicode names.
_PUBLIC_PATH_ASCII_CHARACTERS = frozenset(string.ascii_letters + string.digits + " !\"#$%&'()*+,-./:;<=>?@[]^_`{|}~")

RESERVED_PATHS = {
    "/",
    "/dashboard",
    "/login",
    "/logout",
    "/add_app",
    "/remove_app",
    "/stop_app",
    "/reload_app",
    "/api",
    "/health",
    "/app",
    "/setup",
    "/.well-known",
    "/terminal",
    "/toggle-ssh",
    "/identity",
    "/settings",
    "/system",
    "/docs",
}


def _serialize_links(links: list[AppLink]) -> str:
    """Serialize manifest [[links]] to the JSON stored in ``apps.links``."""
    return json.dumps([{"name": link.name, "path": link.path} for link in links])


def _manifest_column_values(manifest: AppManifest) -> dict[str, object]:
    """The ``apps`` columns that are derived from the manifest, mapped to their
    serialized values.

    Single source of truth shared by install (:func:`insert_and_deploy`) and
    reload (:func:`reload_app_background`) so the two paths can't drift. Reload
    previously only re-wrote a subset (public_paths/links/manifest_raw/name),
    leaving resource limits and other manifest-derived columns stale in the DB
    after an update even though the running container did pick up the new
    values — which surfaced as "the new cpu isn't applied" on the dashboard.

    Excludes columns that are NOT manifest-derived (app_id, local_port,
    repo_path, repo_url, status, container_id): those are set at
    install / port-allocation time and must survive a reload unchanged.
    """
    return {
        "manifest_name": manifest.name,
        "version": manifest.version,
        "description": manifest.description,
        "runtime_type": manifest.runtime_type,
        "health_check": manifest.health_check,
        "container_port": manifest.container_port,
        "memory_mb": manifest.memory_mb,
        "cpu_cores": manifest.cpu_cores,
        "gpu": int(manifest.gpu),
        "public_paths": json.dumps(manifest.public_paths),
        "links": _serialize_links(manifest.links),
        "manifest_raw": manifest.raw_toml,
    }


def deserialize_links(raw: str | None) -> list[AppLink]:
    """Parse the JSON stored in ``apps.links`` back into ``AppLink`` objects.

    Tolerates malformed/missing values (returns ``[]``) so a bad row can't
    take down the dashboard; such a value would indicate corruption since
    the column is only ever written by :func:`_serialize_links`.
    """
    try:
        entries = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        logger.warning("Failed to parse apps.links JSON; treating as empty: {!r}", raw)
        return []
    links: list[AppLink] = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and isinstance(entry.get("path"), str):
            links.append(AppLink(name=entry["name"], path=entry["path"]))
    return links


@attr.s(auto_attribs=True, frozen=True)
class App:
    """In-memory mirror of one row of the ``apps`` table."""

    id: int
    app_id: str
    name: str
    manifest_name: str
    version: str
    description: str | None
    runtime_type: str
    repo_path: str
    repo_url: str | None
    health_check: str | None
    local_port: int
    container_port: int | None
    container_id: str | None
    status: str
    error_message: str | None
    memory_mb: int
    cpu_cores: float
    gpu: int
    public_paths: list[str]
    links: list[AppLink]
    manifest_raw: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "App":
        fields = {f.name: row[f.name] for f in attr.fields(cls)}
        fields["public_paths"] = json.loads(fields["public_paths"] or "[]")
        fields["links"] = deserialize_links(fields["links"])
        return cls(**fields)


def find_app_by_name(name: str) -> App | None:
    row = get_db().execute("SELECT * FROM apps WHERE name = ?", (name,)).fetchone()
    return App.from_row(row) if row else None


def _plain_dir_to_copy(base_url: str) -> str | None:
    """The directory a ``file://`` URL points at when it holds no git repo — git
    can't clone one, so it is copied instead. None when the URL should be cloned."""
    if not base_url.startswith("file://"):
        return None
    local_path = base_url[len("file://") :]
    if not os.path.isdir(local_path):
        raise CloneFailed(f"Local path does not exist: {local_path}")
    is_git = os.path.isdir(os.path.join(local_path, ".git")) or os.path.isfile(os.path.join(local_path, "HEAD"))
    return None if is_git else local_path


async def clone_and_read_manifest(
    repo_url: str, github_token: str | None = None
) -> tuple[AppManifest | None, str | None, str | None]:
    """Clone a repo to a temp dir and read its manifest (``cloudinabottle.toml``).

    Returns (manifest, clone_dir, error). On success error is None.
    """
    manifest, clone_dir, error, _ = await _clone_and_read_manifest(repo_url, github_token)
    return manifest, clone_dir, error


async def _clone_and_read_manifest(
    repo_url: str, github_token: str | None
) -> tuple[AppManifest | None, str | None, str | None, bool]:
    """The implementation of :func:`clone_and_read_manifest`, which also returns whether an error was the clone itself
    failing (which a GitHub token might fix) rather than what it cloned (a bad manifest, no release), which a token
    can't."""
    try:
        base_url, ref = parse_repo_url(repo_url)
    except ValueError as e:
        return None, None, str(e), False

    tmp_parent = tempfile.mkdtemp(prefix="openhost-clone-")
    clone_dir = os.path.join(tmp_parent, "repo")
    try:
        plain_dir = _plain_dir_to_copy(base_url)
        if plain_dir is None:
            await clone_repo(clone_dir, base_url, ref, github_token)
        else:
            try:
                shutil.copytree(plain_dir, clone_dir)
            except OSError as e:
                raise CloneFailed(f"Copy failed: {e}") from e
        manifest = parse_manifest(clone_dir)
        if manifest.ignored_prebuilt_image is not None and ref is None:
            # Restarts and reloads accept this so older manifests keep running (see parse_manifest_from_string), but
            # installing it would build the default branch's head despite the published images. A pinned ref builds
            # either way.
            raise ValueError(
                "[runtime.container].prebuilt_image requires [app].release_tag_format (e.g. release_tag_format = "
                '"semver"): the image is only pulled for releases. To build this app from source instead, install it '
                "with a ref pinned (url@ref)."
            )
        if follows_releases(repo_url, manifest):
            # It installs at its newest release, not the default branch's head (and fails if there is none).
            assert manifest.release_tag_format is not None
            await asyncio.to_thread(checkout_newest_release, clone_dir, manifest.release_tag_format, False)
            manifest = parse_manifest(clone_dir)
        return manifest, clone_dir, None, False
    except CloneFailed as e:
        error, clone_failed = str(e), True
    except (ValueError, ReleaseError) as e:  # ValueError: unparseable manifest
        error, clone_failed = str(e), False
    except subprocess.TimeoutExpired:
        error, clone_failed = "Git clone timed out", True
    except Exception as e:
        error, clone_failed = f"Clone failed: {e}", True
    rmtree_with_sudo_fallback(tmp_parent, raise_on_failure=False)
    return None, None, error, clone_failed


def move_clone_to_app_checkout_dir(clone_dir: str, app_name: str, config: Config) -> str:
    """Move a clone tempdir into the host-only <temp>/app_checkouts/<name>
    location and return the destination path. Used by both /api/add_app
    and the default-apps deploy hook so the on-disk layout matches.

    Also rmtree's the now-empty mkdtemp parent of clone_dir to avoid
    leaking ``openhost-clone-*`` shells.
    """
    final_dir = app_checkout_dir(config.temporary_data_dir, app_name)
    if os.path.exists(final_dir):
        rmtree_with_sudo_fallback(final_dir, raise_on_failure=True)
    os.makedirs(os.path.dirname(final_dir), mode=0o700, exist_ok=True)
    tmp_parent = os.path.dirname(clone_dir)
    shutil.move(clone_dir, final_dir)
    shutil.rmtree(tmp_parent, ignore_errors=True)
    return final_dir


async def clone_with_github_fallback(
    repo_url: str, return_to: str
) -> tuple[AppManifest | None, str | None, str | None, str | None]:
    """Clone a repo, retrying with a stored GitHub OAuth token if needed.

    Returns (manifest, clone_dir, error, authorize_url).
    """
    manifest, tmp_dir, error, clone_failed = await _clone_and_read_manifest(repo_url, None)

    # An SSH URL never clones over HTTPS-authenticated OAuth, so don't bounce
    # the owner through the GitHub authorize flow only to fail again — the
    # error from clone_and_read_manifest already explains to use HTTPS. Nor when
    # the clone worked and what it cloned is the problem: a token can't fix that,
    # and asking for one would hide the real error.
    if error and clone_failed and is_github_repo_url(repo_url) and not is_ssh_url(repo_url):
        clone_error = error
        try:
            token = await get_oauth_token("github", ["repo"], return_to=return_to)
        except OAuthRequired as e:
            return None, None, f"{clone_error} (GitHub OAuth not configured: {e.authorize_url})", e.authorize_url
        except RuntimeError as e:
            return None, None, f"{clone_error} (also failed to fetch GitHub OAuth token: {str(e)})", None
        manifest, tmp_dir, error = await clone_and_read_manifest(repo_url, github_token=token)

    return manifest, tmp_dir, error, None


def validate_manifest(manifest: AppManifest, db: sqlite3.Connection, app_name: str | None = None) -> str | None:
    """Check reserved names and duplicates. Returns error string or None."""
    if app_name is None:
        app_name = manifest.name

    if not is_valid_app_name(app_name):
        return "App name must be lowercase alphanumeric (hyphens allowed, not at start/end)"

    if f"/{app_name}" in RESERVED_PATHS:
        return f"App name '{app_name}' conflicts with a reserved path"

    existing = db.execute("SELECT name FROM apps WHERE name = ?", (app_name,)).fetchone()
    if existing:
        return f"App name already in use by '{existing['name']}'"

    return None


def _mint_unique_app_id(db: sqlite3.Connection) -> str:
    """Mint an app_id that doesn't already exist in the apps table.

    Collisions are vanishingly rare (~70 bits) but the loop is cheap insurance.
    """
    while True:
        candidate = new_app_id()
        if not db.execute("SELECT 1 FROM apps WHERE app_id = ?", (candidate,)).fetchone():
            return candidate


def insert_and_deploy(
    manifest: AppManifest,
    repo_path: str,
    config: Config,
    db: sqlite3.Connection,
    permissions_v2_grants: list[PermissionGrant] | None = None,
    app_name: str | None = None,
    repo_url: str | None = None,
    port_overrides: dict[str, int] | None = None,
) -> str:
    """Insert app into DB and start background deploy.

    Returns app_id. Raises RuntimeError if no port available or
    storage limit is exceeded.

    permissions_v2_grants: list of PermissionGrant objects the owner
        approved on the deploy page.  Only these are granted at install
        time.
    port_overrides: optional dict of label -> host_port from CLI/API.
    """
    if app_name is None:
        app_name = manifest.name

    storage.check_before_deploy(config)
    local_port = allocate_port(config.port_range_start, config.port_range_end)
    app_id = _mint_unique_app_id(db)

    # Apply port overrides from caller (CLI --port flags, etc.)
    mappings = [
        attr.evolve(pm, host_port=port_overrides.get(pm.label, pm.host_port)) if port_overrides else pm
        for pm in manifest.port_mappings
    ]

    # Resolve auto-assigned ports (host_port=0)
    resolved_mappings = resolve_port_mappings(mappings, db, config.port_range_start, config.port_range_end)

    env_vars = make_data_dirs_and_env_vars(
        app_id=app_id,
        app_name=app_name,
        manifest=manifest,
        data_dir=config.persistent_data_dir,
        temp_data_dir=config.temporary_data_dir,
        archive_dir=archive_backend.effective_archive_dir(config, db),
        my_openhost_redirect_domain=config.my_openhost_redirect_domain,
        zone_domain=primary_domain(db).name,
        router_public_url=primary_domain(db).url,
        port=config.port,
        owner_username=read_owner_username(db) or DEFAULT_OWNER_USERNAME,
    )

    # Manifest-derived columns come from the shared helper so install and
    # reload write exactly the same set; non-manifest columns (identity, repo
    # location, allocated port, initial status) are set here only.
    manifest_columns = _manifest_column_values(manifest)
    install_columns: dict[str, object] = {
        "app_id": app_id,
        "name": app_name,
        "repo_path": repo_path,
        "repo_url": repo_url,
        "local_port": local_port,
        "status": "building",
        **manifest_columns,
    }
    _columns = list(install_columns)
    db.execute(
        f"INSERT INTO apps ({', '.join(_columns)}) VALUES ({', '.join('?' for _ in _columns)})",
        tuple(install_columns[c] for c in _columns),
    )

    # Store resolved port mappings
    for pm in resolved_mappings:
        db.execute(
            "INSERT INTO app_port_mappings (app_id, label, container_port, host_port) VALUES (?, ?, ?, ?)",
            (app_id, pm.label, pm.container_port, pm.host_port),
        )

    for db_name in manifest.sqlite_dbs:
        db_path = env_vars.get(f"OPENHOST_SQLITE_{db_name.upper()}", "")
        db.execute(
            "INSERT INTO app_databases (app_id, db_name, db_path) VALUES (?, ?, ?)",
            (app_id, db_name, db_path),
        )
    app_token = env_vars.get("OPENHOST_APP_TOKEN")
    if app_token:
        app_token_hash = hashlib.sha256(app_token.encode()).hexdigest()
        db.execute(
            "INSERT OR REPLACE INTO app_tokens (app_id, token_hash) VALUES (?, ?)",
            (app_id, app_token_hash),
        )

    register_services_provided_by_app(app_id, manifest, db)

    db.commit()

    if permissions_v2_grants:
        for entry in permissions_v2_grants:
            grant_permission_v2(
                consumer_app_id=app_id,
                service_url=entry.service_url,
                grant_payload=entry.grant,
            )

    threading.Thread(
        target=deploy_app_background,
        args=(manifest, repo_path, config),
        kwargs={"app_id": app_id, "app_name": app_name, "env_vars": env_vars},
        daemon=True,
    ).start()

    return app_id


def deploy_app_background(
    manifest: AppManifest,
    repo_path: str,
    config: Config,
    app_id: str,
    app_name: str | None = None,
    env_vars: dict[str, str] | None = None,
) -> None:
    """Build and start an app in a background thread."""
    if app_name is None:
        app_name = manifest.name

    db = sqlite3.connect(config.db_path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    try:
        storage.check_before_deploy(config)

        _build_then_run_app(
            app_id,
            app_name,
            repo_path,
            manifest,
            db,
            config,
            max_build_attempts=3,
            env_vars=env_vars,
        )
    except Exception as e:
        logger.exception("Failed to deploy {}", app_name)
        db.execute(
            "UPDATE apps SET status = 'error', error_message = ? WHERE app_id = ?",
            (str(e), app_id),
        )
        db.commit()
    finally:
        db.close()


def wait_for_ready(local_port: int, timeout: int = 60) -> bool:
    """Poll the app's local port until it responds to HTTP. Returns True if ready."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(f"http://127.0.0.1:{local_port}/", timeout=2)
            if r.status_code < 500:
                return True
        except (
            httpx.ConnectError,
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            httpx.ReadError,
            ConnectionResetError,
        ):
            pass
        time.sleep(1)
    return False


def _load_port_mappings_from_db(app_id: str, db: sqlite3.Connection) -> list[PortMapping]:
    """Load resolved port mappings from the database."""
    rows = db.execute(
        "SELECT label, container_port, host_port FROM app_port_mappings WHERE app_id = ?",
        (app_id,),
    ).fetchall()
    return [PortMapping(label=r["label"], container_port=r["container_port"], host_port=r["host_port"]) for r in rows]


def _mark_app_starting(db: sqlite3.Connection, app_id: str) -> None:
    """Keep durable promotion recovery intent until launch reaches a terminal state."""
    db.execute(
        "UPDATE apps SET status = 'starting', "
        "error_message = CASE WHEN error_message = ? THEN error_message ELSE NULL END "
        "WHERE app_id = ?",
        (PRIMARY_DOMAIN_RESTART_MARKER, app_id),
    )
    db.commit()


def run_app_image(
    app_id: str,
    image_tag: str,
    manifest: AppManifest,
    db: sqlite3.Connection,
    config: Config,
    env_vars: dict[str, str] | None = None,
) -> None:
    """Prepare and run an existing image using persisted runtime settings."""
    app_row = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    if app_row is None:
        raise RuntimeError(f"No app found with id {app_id}")

    app_name = app_row["name"]
    local_port = app_row["local_port"]
    container_id: str | None = None
    launch_started = False
    try:
        if manifest.app_archive and not archive_backend.is_archive_dir_healthy(config, db):
            # The mountpoint is a plain local directory while the archive is down: starting the app would put its
            # archive writes on local disk, hidden under the archive once it mounts again.
            raise RuntimeError(
                "The archive tier is not mounted, so this app (which requires app_archive) was not started. "
                "See the dashboard's Archive backend panel."
            )
        if env_vars is None:
            env_vars = make_data_dirs_and_env_vars(
                app_id=app_id,
                app_name=app_name,
                manifest=manifest,
                data_dir=config.persistent_data_dir,
                temp_data_dir=config.temporary_data_dir,
                archive_dir=archive_backend.effective_archive_dir(config, db),
                my_openhost_redirect_domain=config.my_openhost_redirect_domain,
                zone_domain=primary_domain(db).name,
                router_public_url=primary_domain(db).url,
                port=config.port,
                owner_username=read_owner_username(db) or DEFAULT_OWNER_USERNAME,
            )
        app_token = env_vars.get("OPENHOST_APP_TOKEN")
        if app_token:
            db.execute(
                "INSERT OR REPLACE INTO app_tokens (app_id, token_hash) VALUES (?, ?)",
                (app_id, hashlib.sha256(app_token.encode()).hexdigest()),
            )
        register_services_provided_by_app(app_id, manifest, db)
        port_mappings = _load_port_mappings_from_db(app_id, db)

        _mark_app_starting(db, app_id)

        launch_started = True
        container_id = run_container(
            app_name,
            image_tag,
            manifest,
            local_port,
            env_vars,
            config.persistent_data_dir,
            config.temporary_data_dir,
            archive_backend.effective_archive_dir(config, db),
            port_mappings=port_mappings,
        )
        db.execute(
            "UPDATE apps SET container_id = ? WHERE app_id = ?",
            (container_id, app_id),
        )
        db.commit()

        if wait_for_ready(local_port):
            db.execute(
                "UPDATE apps SET status = 'running', error_message = NULL WHERE app_id = ?",
                (app_id,),
            )
        else:
            db.execute(
                "UPDATE apps SET status = 'error', error_message = ? WHERE app_id = ?",
                ("App started but not responding to HTTP", app_id),
            )
        db.commit()
    except Exception as e:
        db.rollback()
        cleanup_failed = False
        if container_id is not None:
            try:
                stop_container(container_id)
            except Exception:
                cleanup_failed = True
                logger.exception("Failed to clean up container {} after launch failure", container_id)
        persisted_container_id = container_id if cleanup_failed else None
        if not launch_started:
            persisted_container_id = app_row["container_id"]
        try:
            db.execute(
                "UPDATE apps SET status = 'error', error_message = ?, container_id = ? WHERE app_id = ?",
                (str(e), persisted_container_id, app_id),
            )
            db.commit()
        except sqlite3.Error:
            db.rollback()
            logger.exception("Failed to record launch failure for {}", app_id)
        raise


def _sync_port_mappings(
    app_id: str,
    new_mappings: list[PortMapping],
    db: sqlite3.Connection,
    config: Config,
) -> None:
    """Sync port mappings on reload: preserve existing host_port, handle adds/removes."""
    existing = {
        r["label"]: r
        for r in db.execute(
            "SELECT label, container_port, host_port FROM app_port_mappings WHERE app_id = ?",
            (app_id,),
        ).fetchall()
    }

    new_labels = {pm.label for pm in new_mappings}
    old_labels = set(existing.keys())

    # Remove labels no longer in manifest
    for removed in old_labels - new_labels:
        db.execute(
            "DELETE FROM app_port_mappings WHERE app_id = ? AND label = ?",
            (app_id, removed),
        )

    # Build list for resolve: preserve existing host_port, new ones get 0 (auto)
    to_resolve: list[PortMapping] = []
    for pm in new_mappings:
        if pm.label in existing:
            to_resolve.append(attr.evolve(pm, host_port=existing[pm.label]["host_port"]))
        else:
            to_resolve.append(pm)

    resolved = resolve_port_mappings(
        to_resolve, db, config.port_range_start, config.port_range_end, exclude_app_id=app_id
    )

    # Upsert resolved mappings
    for pm in resolved:
        if pm.label in existing:
            db.execute(
                "UPDATE app_port_mappings SET container_port = ?, host_port = ? WHERE app_id = ? AND label = ?",
                (pm.container_port, pm.host_port, app_id, pm.label),
            )
        else:
            db.execute(
                "INSERT INTO app_port_mappings (app_id, label, container_port, host_port) VALUES (?, ?, ?, ?)",
                (app_id, pm.label, pm.container_port, pm.host_port),
            )


def stop_running_archive_apps(
    db: sqlite3.Connection,
    config: Config,
    stopped_out: list[str] | None = None,
) -> list[str]:
    """Stop every RUNNING app that uses the archive tier; return their app_ids.

    Used to quiesce the archive mount before a local->S3 migration restarts
    the JuiceFS FUSE mount: no app may write into the local store during the
    sync (that write would be lost when the volume re-points to S3), and
    ``systemctl stop openhost-juicefs`` cannot cleanly unmount while a
    container still has the mount open.  The caller restarts these apps once
    the mount is back (via ``restart_apps_by_id``).

    ``stop_app_process`` stops the container but does NOT update the DB status
    and never raises, so we verify quiescence against the real container state
    (``is_container_running``), NOT the ``apps.status`` column.  If any archive
    container is still running after the stop attempt we raise: proceeding
    while a container may still be writing to the archive risks silent data
    loss, so we abort and let the caller fail-open (the local backend stays
    intact).

    ``stopped_out``, when provided, is appended to incrementally as each
    container is stopped, so the caller can restart the already-stopped apps
    even if this function later raises (the return value is lost on ``raise``).
    """
    recorded: list[str] = stopped_out if stopped_out is not None else []
    rows = db.execute("SELECT app_id, name, container_id, status, manifest_raw FROM apps").fetchall()
    still_running: list[str] = []
    for row in rows:
        if row["status"] != "running":
            continue
        if not archive_backend.manifest_uses_archive(row["manifest_raw"] or ""):
            continue
        logger.info("stopping archive-using app {} before archive migration", row["name"])
        try:
            stop_app_process(row)
        except Exception:
            logger.exception("failed to stop app {} before archive migration", row["name"])
        recorded.append(row["app_id"])
        # Verify against the real container state (stop_app_process is
        # best-effort and doesn't touch the DB).
        container_id = row["container_id"]
        if container_id and is_container_running(container_id):
            still_running.append(row["name"])

    if still_running:
        raise RuntimeError(
            f"could not stop archive-using app(s) before migration: {', '.join(still_running)}; "
            "aborting so the sync can't race a live writer (local backend left intact)"
        )
    return recorded


def restart_apps_by_id(app_ids: list[str], db: sqlite3.Connection, config: Config) -> None:
    """Restart each app by id (best-effort).  Companion to
    ``stop_running_archive_apps`` for the migration quiesce/resume dance."""
    for app_id in app_ids:
        try:
            restart_app_process(app_id, db, config)
        except Exception:
            logger.exception("failed to restart app {} after archive migration remount", app_id)


class ImageSource(enum.Enum):
    # Built from the checkout's Dockerfile: the app doesn't set prebuilt_image, or doesn't follow releases (see
    # releases.follows_releases), so doesn't pull one.
    BUILT = "built"
    # The release's prebuilt image, verified against its source repo and commit (our app repos).
    PULLED_VERIFIED = "pulled_verified"
    # The release's prebuilt image, pulled unverified (third-party app repos).
    PULLED_UNVERIFIED = "pulled_unverified"
    # The release's prebuilt image couldn't be fetched or verified, so its Dockerfile was built instead.
    FALLBACK_BUILT = "fallback_built"


@attr.s(auto_attribs=True, frozen=True)
class PreparedImage:
    """The app's image, ready to run, and where it came from. ``source`` says whether a deploy runs a verified image,
    an unverified one, or one built locally (as the app always is, or in place of its prebuilt image)."""

    tag: str
    source: ImageSource


def start_app_process(
    app_id: str, db: sqlite3.Connection, config: Config, prepared_image: PreparedImage | None = None
) -> None:
    """Launch the current checkout of an app: run ``prepared_image`` if given (an image already produced for this
    checkout, see prepare_app_image), otherwise produce one first by building or pulling."""
    app_row = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    storage.check_before_deploy(config)
    app_name = app_row["name"]

    manifest = parse_manifest(app_row["repo_path"])
    _mark_app_starting(db, app_id)

    if prepared_image is None:
        _build_then_run_app(app_id, app_name, app_row["repo_path"], manifest, db, config)
    else:
        _run_prepared_image(app_id, prepared_image, manifest, db, config)


def _build_then_run_app(
    app_id: str,
    app_name: str,
    repo_path: str,
    manifest: AppManifest,
    db: sqlite3.Connection,
    config: Config,
    *,
    max_build_attempts: int = 1,
    env_vars: dict[str, str] | None = None,
) -> None:
    """Produce the app's image (see prepare_app_image), then run it."""
    prepared_image = prepare_app_image(
        app_name,
        repo_path,
        manifest,
        app_repo_url(app_id, db),
        config.temporary_data_dir,
        log=app_log_writer(app_name, config),
        max_build_attempts=max_build_attempts,
    )
    _run_prepared_image(app_id, prepared_image, manifest, db, config, env_vars=env_vars)


def _run_prepared_image(
    app_id: str,
    prepared_image: PreparedImage,
    manifest: AppManifest,
    db: sqlite3.Connection,
    config: Config,
    env_vars: dict[str, str] | None = None,
) -> None:
    """Run an image prepare_app_image just produced for the app's checkout. Every deploy of a new image goes through
    here, whether it was produced right before (_build_then_run_app) or by an update before it stopped the running
    version; a restart reruns the existing tag with run_app_image directly."""
    run_app_image(app_id, prepared_image.tag, manifest, db, config, env_vars=env_vars)


def head_commit(repo_path: str) -> str:
    result = subprocess.run(
        git_command("rev-parse", "HEAD"), cwd=repo_path, capture_output=True, text=True, timeout=10
    )
    if result.returncode != 0:
        raise RuntimeError(f"Could not read the deployed commit in {repo_path}: {result.stderr.strip()}")
    return result.stdout.strip()


def _build_with_retries(
    app_name: str, repo_path: str, manifest: AppManifest, temp_data_dir: str, max_build_attempts: int
) -> str:
    """Build the checkout's Dockerfile, retrying transient failures. Returns the image tag."""
    if max_build_attempts < 1:
        raise ValueError(f"max_build_attempts must be at least 1, got {max_build_attempts}")
    for attempt in range(1, max_build_attempts + 1):
        try:
            return build_image(
                app_name,
                repo_path,
                manifest.container_image,
                temp_data_dir=temp_data_dir,
                memory_mb=manifest.effective_build_memory_mb,
            )
        except RuntimeError as e:
            if BUILD_CACHE_CORRUPT_MARKER in str(e) or attempt == max_build_attempts:
                raise
            logger.warning(
                "Container build attempt {}/{} for {} failed, retrying in {}s",
                attempt,
                max_build_attempts,
                app_name,
                attempt * 5,
            )
            time.sleep(attempt * 5)
    raise AssertionError("the last attempt returns or raises")


def prepare_app_image(
    app_name: str,
    repo_path: str,
    manifest: AppManifest,
    repo_url: str | None,
    temp_data_dir: str,
    log: Callable[[str], None],
    max_build_attempts: int = 1,
) -> PreparedImage:
    """Produce the image to run the checked-out commit as ``openhost-<app>:latest``. An app that follows releases and
    sets ``prebuilt_image`` pulls the release's prebuilt image. An unavailable image falls back after retries; a
    verification failure falls back immediately, without running the rejected image. Other local errors still fail.
    Every other app builds its
    checkout. Building only moves the tag once it succeeds, so a failure here leaves whatever is running, and the image
    it runs, alone."""
    if manifest.prebuilt_image is None or not follows_releases(repo_url, manifest):
        return PreparedImage(
            tag=_build_with_retries(app_name, repo_path, manifest, temp_data_dir, max_build_attempts),
            source=ImageSource.BUILT,
        )
    commit = head_commit(repo_path)
    try:
        pulled = pull_prebuilt_image(
            app_name, manifest.prebuilt_image, commit, repo_url, log=log, retry_delays=PULL_RETRY_DELAYS_SECONDS
        )
    except (ImageUnavailableError, ImageVerificationError) as e:
        return _build_in_place_of_prebuilt(
            app_name, repo_path, manifest, commit, e, temp_data_dir, log, max_build_attempts
        )
    return PreparedImage(
        tag=pulled.tag, source=ImageSource.PULLED_VERIFIED if pulled.verified else ImageSource.PULLED_UNVERIFIED
    )


def _build_in_place_of_prebuilt(
    app_name: str,
    repo_path: str,
    manifest: AppManifest,
    commit: str,
    prebuilt_error: ImageUnavailableError | ImageVerificationError,
    temp_data_dir: str,
    log: Callable[[str], None],
    max_build_attempts: int,
) -> PreparedImage:
    reason = "could not be verified" if isinstance(prebuilt_error, ImageVerificationError) else "is unavailable"
    level = "ERROR" if isinstance(prebuilt_error, ImageVerificationError) else "WARNING"
    log(
        f"{level}: the prebuilt image {manifest.prebuilt_image}:{commit} {reason} ({prebuilt_error}); "
        "falling back to building it locally from the release's Dockerfile"
    )
    logger.log(
        level,
        "{}: prebuilt image {}:{} {}; building locally: {}",
        app_name,
        manifest.prebuilt_image,
        commit,
        reason,
        prebuilt_error,
    )
    try:
        tag = _build_with_retries(app_name, repo_path, manifest, temp_data_dir, max_build_attempts)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(
            f"The prebuilt image {reason} ({prebuilt_error}), and building it locally failed: {e}"
        ) from e
    log(f"Built {commit} locally in place of its prebuilt image")
    return PreparedImage(tag=tag, source=ImageSource.FALLBACK_BUILT)


def app_repo_url(app_id: str, db: sqlite3.Connection) -> str | None:
    row = db.execute("SELECT repo_url FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    return row["repo_url"] if row else None


def app_log_writer(app_name: str, config: Config) -> Callable[[str], None]:
    """Appends lines to the app's build log (shown on its detail page)."""
    log_file = app_log_path(app_name, config)

    def _log(msg: str) -> None:
        logger.info("{}: {}", app_name, msg)
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        with open(log_file, "a") as f:
            f.write(msg + "\n")

    return _log


def restart_app_process(app_id: str, db: sqlite3.Connection, config: Config) -> None:
    """Recreate an app container from its existing tagged image without building."""
    app_row = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    if app_row is None:
        raise RuntimeError(f"No app found with id {app_id}")

    storage.check_before_deploy(config)
    manifest_raw = app_row["manifest_raw"]
    manifest = parse_manifest_from_string(manifest_raw) if manifest_raw else parse_manifest(app_row["repo_path"])
    run_app_image(app_id, app_image_tag(app_row["name"]), manifest, db, config)


def app_log_path(app_name: str, config: Config) -> str:
    """Return the build log file path for an app."""
    return os.path.join(config.temporary_data_dir, "app_temp_data", app_name, "docker.log")


def app_container_log_path(app_name: str, config: Config) -> str:
    """Return the container runtime log file path for an app."""
    return os.path.join(config.temporary_data_dir, "app_temp_data", app_name, "container.log")


def _remote_default_branch(repo_path: str, log: Callable[[str], None]) -> tuple[str | None, str | None]:
    """Resolve origin's current default branch (e.g. ``main``/``master``) by asking the remote.

    Returns ``(branch, error)``. Uses ``git ls-remote --symref origin HEAD`` rather than ``git remote set-head
    --auto``, which fails when the default branch hasn't been fetched yet (eg right after the remote renamed it). On
    auth/network failure we return an error string for the caller's token-retry path to act on; ``(None, None)``
    means the remote was reachable but didn't report a default branch (caller falls back to a plain pull on the
    current branch).
    """
    log("$ git ls-remote --symref origin HEAD")
    result = subprocess.run(
        git_command("ls-remote", "--symref", "origin", "HEAD"),
        cwd=repo_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None, result.stderr.strip() or result.stdout.strip() or "failed to query remote default branch"
    first_line = result.stdout.splitlines()[0] if result.stdout else ""
    prefix = "ref: refs/heads/"
    if not first_line.startswith(prefix):
        return None, None
    name = first_line.removeprefix(prefix).split("\t", 1)[0]
    return (name or None), None


def git_pull(
    repo_path: str,
    app_name: str,
    github_token: str | None = None,
    log_file: str | None = None,
    repo_url: str | None = None,
) -> tuple[bool, str | None]:
    """Try to git pull. Returns (ok, error_msg)."""

    def _redact(msg: str) -> str:
        return msg.replace(github_token, "***") if github_token else msg

    def _log(msg: str) -> None:
        msg = _redact(msg)
        logger.info("{}: {}", app_name, msg)
        if log_file:
            with open(log_file, "a") as f:
                f.write(msg + "\n")

    # ``ref`` is the branch/tag/commit pinned via the ``url@ref`` suffix of the
    # stored repo_url. When set, we fetch and hard-checkout it so that editing
    # the upstream branch actually switches branches. When unset, the app tracks
    # origin's default branch: we resolve it afresh on every pull, so the app
    # follows the remote when its default branch changes (eg master renamed to
    # main), rather than sticking on whatever branch happened to be checked out.
    ref: str | None = None
    if repo_url:
        try:
            base_url, ref = parse_repo_url(repo_url)
        except ValueError as e:
            _log(str(e))
            return False, str(e)
        try:
            subprocess.run(
                git_command("remote", "set-url", "origin", base_url),
                cwd=repo_path,
                capture_output=True,
                timeout=10,
            )
        except Exception as e:
            _log(f"failed to set remote url: {e}")
            return False, str(e)

    original_url = None
    if github_token:
        try:
            result = subprocess.run(
                git_command("remote", "get-url", "origin"),
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            original_url = result.stdout.strip()
            authed_url = inject_github_token_in_url(original_url, github_token)
            if authed_url != original_url:
                subprocess.run(
                    git_command("remote", "set-url", "origin", authed_url),
                    cwd=repo_path,
                    capture_output=True,
                    timeout=10,
                )
        except Exception:
            pass

    def _run(cmd: list[str], timeout: int = 60) -> tuple[bool, str | None]:
        _log("$ " + " ".join(cmd))
        result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, timeout=timeout)
        if result.stdout.strip():
            _log(result.stdout.strip())
        if result.stderr.strip():
            _log(result.stderr.strip())
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip() or f"{' '.join(cmd)} failed"
            return False, _redact(err)
        return True, None

    def _restore_origin() -> None:
        if github_token and original_url:
            subprocess.run(
                git_command("remote", "set-url", "origin", original_url),
                cwd=repo_path,
                capture_output=True,
                timeout=10,
            )

    def _update_submodules() -> tuple[bool, str | None]:
        if not os.path.exists(os.path.join(repo_path, ".gitmodules")):
            return True, None
        # Sync recorded submodule URLs against the clean origin URL (relative
        # .gitmodules paths resolve against it), so the token never lands in a
        # config file; auth rides only in the ephemeral insteadOf config.
        _restore_origin()
        ok, err = _run(git_command("submodule", "sync", "--recursive"))
        if not ok:
            return False, err
        return _run(
            git_command(*github_token_git_config(github_token), "submodule", "update", "--init", "--recursive"),
            timeout=300,
        )

    tracks_default_branch = not ref
    try:
        if not ref:
            # No pinned ref: resolve origin's default branch and switch to it.
            ref, default_err = _remote_default_branch(repo_path, _log)
            if default_err:
                # Likely auth/network — surface so the caller can retry with a token.
                return False, default_err
        if not ref:
            # Couldn't determine a default branch; pull the current one.
            ok, err = _run(git_command("pull"))
            if not ok:
                return False, err
            return _update_submodules()

        # Fetch the pinned ref and hard-reset the working tree to it.
        # TODO: this duplicates the branch-vs-tag checkout in
        # git_ops.hard_checkout_ref (the system_agent update path), which also
        # runs ``git clean -fd`` to drop untracked files that can shadow modules
        # removed/renamed between revisions. We omit the clean (parity with the
        # old ``git pull`` behaviour). Decide whether to converge the two paths
        # and/or add ``git clean -fd`` here so stale untracked files don't leak
        # into the Docker build context.
        ok, err = _run(git_command("fetch", "origin", ref))
        if not ok:
            return False, err
        # A branch ref materialises as the remote-tracking ``origin/<ref>``;
        # check it out as a local branch so it tracks and future pulls update
        # cleanly (mirrors the system_agent update flow). A tag or commit SHA
        # has no ``origin/<ref>`` branch, so fall back to a detached checkout
        # of the just-fetched FETCH_HEAD.
        is_branch = (
            subprocess.run(
                git_command("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{ref}"),
                cwd=repo_path,
                capture_output=True,
                timeout=10,
            ).returncode
            == 0
        )
        if is_branch:
            ok, err = _run(git_command("checkout", "-fB", ref, f"origin/{ref}"))
        else:
            ok, err = _run(git_command("checkout", "-f", "FETCH_HEAD"))
        if not ok:
            return False, err
        if tracks_default_branch and is_branch:
            # Keep refs/remotes/origin/HEAD in step with the remote's default, as a fresh clone would have it.
            try:
                ok, err = _run(git_command("remote", "set-head", "origin", ref))
                if not ok:
                    logger.warning("{}: could not update origin/HEAD: {}", app_name, err)
            except (OSError, subprocess.TimeoutExpired) as e:
                logger.warning("{}: could not update origin/HEAD: {}", app_name, e)
        return _update_submodules()
    except Exception as e:
        _log(f"git update failed: {e}")
        return False, str(e)
    finally:
        if github_token and original_url:
            subprocess.run(
                git_command("remote", "set-url", "origin", original_url),
                cwd=repo_path,
                capture_output=True,
                timeout=10,
            )


def reload_app_background(
    app_id: str, repo_path: str, config: Config, prepared_image: PreparedImage | None = None
) -> None:
    """Reload an app in a background thread: re-read manifest, rebuild (unless ``prepared_image`` is the checkout's
    image already, as when an update produced it before stopping the app), start."""
    db = sqlite3.connect(config.db_path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    try:
        app_row = db.execute("SELECT name FROM apps WHERE app_id = ?", (app_id,)).fetchone()
        if app_row is None:
            logger.error("reload_app_background: no app with id {}", app_id)
            return
        app_name = app_row["name"]

        if repo_path and os.path.isdir(os.path.join(repo_path, ".git")):
            pass  # git pull already done before background thread
        else:
            source_dir = os.path.join(config.apps_dir, app_name)
            if not os.path.isdir(source_dir):
                source_dir = None  # type: ignore[assignment]
                for entry in os.listdir(config.apps_dir):
                    candidate = os.path.join(config.apps_dir, entry)
                    if find_manifest_path(candidate) is not None:
                        try:
                            m = parse_manifest(candidate)
                            if m.name == app_name:
                                source_dir = candidate
                                break
                        except ValueError:
                            pass
            if source_dir and os.path.isdir(source_dir):
                if os.path.exists(repo_path):
                    # Git clones can leave read-only objects that plain
                    # shutil.rmtree refuses; fall back to sudo rm -rf.
                    rmtree_with_sudo_fallback(repo_path, raise_on_failure=True)
                shutil.copytree(source_dir, repo_path)
                logger.info("Re-copied {} from {}", app_name, source_dir)

        manifest = None
        if repo_path and os.path.isdir(repo_path):
            try:
                manifest = parse_manifest(repo_path)
                # Re-sync ALL manifest-derived columns (resource limits,
                # health_check, container_port, version, etc.), not just a
                # subset, so the DB reflects what the reloaded container is
                # actually run with. Without this, a manifest change like a new
                # cpu_cores took effect on the container but the DB (and thus the
                # dashboard/diagnostics) kept showing the install-time value.
                manifest_columns = _manifest_column_values(manifest)
                _set_cols = list(manifest_columns)
                db.execute(
                    f"UPDATE apps SET {', '.join(f'{c} = ?' for c in _set_cols)} WHERE app_id = ?",
                    (*(manifest_columns[c] for c in _set_cols), app_id),
                )

                # Diff port mappings: preserve existing host_port for unchanged labels
                _sync_port_mappings(app_id, manifest.port_mappings, db, config)

                # Re-register v2 service providers from the new manifest.
                register_services_provided_by_app(app_id, manifest, db)

                db.commit()
            except ValueError:
                logger.warning("Failed to re-read manifest for {} during reload", app_id)
            # Permissions are not touched here. New permissions declared in an
            # updated manifest are gated before this background reload even
            # starts: _reload_app_impl refuses to rebuild until the owner has
            # explicitly approved them (mirroring the install-time approval),
            # so by the time we get here the required grants already exist.

        start_app_process(app_id, db, config, prepared_image=prepared_image)
    except Exception as e:
        logger.exception("Failed to reload {}", app_id)
        db.execute(
            "UPDATE apps SET status = 'error', error_message = ? WHERE app_id = ?",
            (str(e), app_id),
        )
        db.commit()
    finally:
        db.close()


def remove_app_background(app_id: str, keep_data: bool, config: Config) -> None:
    """Tear an app down in a background thread.

    Caller flips the row to ``status='removing'`` before spawning this.
    Stop/remove/deprovision errors are logged and swallowed so the
    final DELETE still runs and the row never gets stuck in 'removing'.
    If anything escapes the inner handlers, the outer except flips the
    row to 'error' so the operator can retry.
    """
    db = sqlite3.connect(config.db_path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    # FK enforcement is per-connection and OFF by default; without it
    # the final DELETE wouldn't cascade and child rows in app_tokens,
    # permissions, etc. would be orphaned.
    db.execute("PRAGMA foreign_keys = ON")
    try:
        app_row = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
        if app_row is None:
            return
        app_name = app_row["name"]

        try:
            stop_app_process(app_row)
        except Exception:
            logger.exception("stop_app_process failed during remove of {}", app_name)
        try:
            remove_image(app_name)
        except Exception:
            logger.exception("remove_image failed during remove of {}", app_name)
        try:
            if keep_data:
                deprovision_temp_data(app_name, config.temporary_data_dir)
            else:
                deprovision_data(
                    app_name,
                    config.persistent_data_dir,
                    config.temporary_data_dir,
                    archive_backend.effective_archive_dir(config, db),
                )
        except Exception:
            logger.exception("Failed to deprovision data for {}", app_name)

        db.execute("DELETE FROM apps WHERE app_id = ?", (app_id,))
        db.commit()
        logger.info("Removed app {} (keep_data={})", app_name, keep_data)
    except Exception:
        logger.exception("remove_app_background failed for {}", app_id)
        try:
            db.execute(
                "UPDATE apps SET status = 'error', error_message = ? WHERE app_id = ?",
                ("Removal failed; retry from the dashboard. See server logs for details.", app_id),
            )
            db.commit()
        except sqlite3.Error:
            logger.exception("Could not record removal failure for {}", app_id)
    finally:
        db.close()


def get_app_from_hostname(host: str, db: sqlite3.Connection) -> App | None:
    """Extract+validate app name from a Host header value (or litestar's request.url.netloc; ie example.com[:port])
    by assuming that app_name is a subdir of one of the configured domains (as is convention).

    The host is matched against every configured Domain (see Domain.match), so an app is
    reachable under any domain the instance answers on (e.g. both `<app>.host.example.com` and
    `<app>.myhost.local`).  Matching is case-insensitive.

    returns None if an app cannot be matched from the header.

    if a configured domain is host.imbue.com:
        ha-tunnel.zplizzi.host.imbue.com -> "ha-tunnel"
        zplizzi.host.imbue.com -> None
        localhost:8080 -> None
    """
    matched = Domain.match(db, host)
    if matched is None:
        return None
    app_name = matched.app_name_from_hostname(host)
    return find_app_by_name(app_name) if app_name is not None else None


def is_public_path(app: App, request_path: str) -> bool:
    """Match a decoded path to a public prefix; use is_public_request_path for untrusted request bytes."""
    return any(request_path == pp or request_path.startswith(pp.rstrip("/") + "/") for pp in app.public_paths)


def _is_unambiguous_path(request_path: str) -> bool:
    """Check one decoded form for a rooted path, allowed characters, and non-traversal segments."""
    rooted_path = request_path.startswith("/") and not request_path.startswith("//")
    allowed_characters = all(
        character in _PUBLIC_PATH_ASCII_CHARACTERS or ord(character) >= 128 for character in request_path
    )
    # Some backends strip matrix parameters before interpreting a segment, so '..;x' is traversal too.
    ordinary_segments = all(segment.partition(";")[0] not in (".", "..") for segment in request_path.split("/"))
    return rooted_path and allowed_characters and ordinary_segments


def is_public_request_path(app: App, raw_path: bytes) -> bool:
    """Authorize raw HTTP/WebSocket paths only when every decoded form is unambiguously public.

    Checking only a prefix could let downstream decoding or normalization reach a private route.
    This checks access without rewriting the URL; wholly public apps have no private routes to protect.
    """
    if "/" in app.public_paths:
        return True

    return is_request_path_within(raw_path, app.public_paths)


def is_request_path_within(raw_path: bytes, prefixes: list[str]) -> bool:
    """Require every decoded form to stay within the given path prefixes."""
    # These shouldn't exist in a raw path:
    # # is only used client-side and shouldn't be sent unencoded.
    # the query arguments (?=..) should already be split off by the server so ? should be impossible here.
    if b"#" in raw_path or b"?" in raw_path:
        return False

    # ASGI's decoded path may have replaced invalid UTF-8. Validate the bytes we actually forward.
    try:
        request_path = unquote(raw_path.decode("ascii"), errors="strict")
    except UnicodeDecodeError:
        return False

    # Clients and backends can normalize or decode paths after authorization. Require each decoded
    # form to remain public and unambiguous, without rewriting the original URL (which may be signed).
    # Bound repeated decoding so deeply nested encodings cannot make authorization quadratic.
    for _ in range(_MAX_PUBLIC_PATH_CHECKS):
        matches = any(request_path == p or request_path.startswith(p.rstrip("/") + "/") for p in prefixes)
        if not (_is_unambiguous_path(request_path) and matches):
            return False
        try:
            decoded = unquote(request_path, errors="strict")
        except UnicodeDecodeError:
            return False
        if decoded == request_path:
            return True
        request_path = decoded
    return False


# ─── updates ───
#
# What an update installs, from the app's page (web/routes/api/apps.py) or the scheduled run (core/auto_update/apps.py):
# everything between pulling the app's upstream and stopping the running version. Which apps to update, how to ask for
# GitHub access, and what to do with each outcome stay with the caller.


class UpdateNotApplied(RuntimeError):
    """The update can't be applied. The checkout is back at the running version, which is still running."""


class UpdateNeedsApproval(Exception):
    """The update changes a setting that needs review, or declares a new permission, and the owner hasn't approved it.
    The checkout is back at the running version, which is still running."""

    def __init__(self, review: UpdateReview) -> None:
        super().__init__(review.describe())
        self.review = review


@attr.s(auto_attribs=True, frozen=True)
class StagedUpdate:
    """An update checked out and ready to replace the running version. ``pre_sha`` is the version the app is running
    and ``post_sha`` the one checked out, either None if it couldn't be read (the update then can't be rolled back)."""

    pre_sha: str | None
    post_sha: str | None
    release: str | None
    # The image produced for an app that follows releases; None for one the reload builds after the stop.
    prepared_image: PreparedImage | None

    @property
    def changed(self) -> bool:
        return self.pre_sha is None or self.post_sha is None or self.post_sha != self.pre_sha

    def describe(self) -> str:
        version = f"{(self.pre_sha or 'unknown')[:8]} -> {(self.post_sha or 'unknown')[:8]}"
        return version + (f" (release {self.release})" if self.release is not None else "")


def _parsed_update_manifest(repo_path: str) -> AppManifest | None:
    try:
        return parse_manifest(repo_path)
    except ValueError:
        return None  # the reload itself reports an unparseable manifest


async def check_out_update_release(repo_path: str, repo_url: str | None) -> str | None:
    """After a pull: an app that follows releases (see releases.follows_releases) deploys its newest release, not the
    head just pulled, so check that release out and return it. Returns None for an app that deploys the pulled head.
    Raises :class:`UpdateNotApplied` if there's no release to check out."""
    manifest = _parsed_update_manifest(repo_path)
    if manifest is None or not follows_releases(repo_url, manifest):
        return None
    assert manifest.release_tag_format is not None
    try:
        return await asyncio.to_thread(checkout_newest_release, repo_path, manifest.release_tag_format, True)
    except ReleaseError as e:
        raise UpdateNotApplied(str(e)) from e


async def prepare_update_image(
    app_name: str, repo_path: str, repo_url: str | None, config: Config
) -> PreparedImage | None:
    """Produce the image an app that follows releases will run, before its running version is stopped: the release's
    prebuilt image if it sets one, otherwise (or when that can't be fetched) a local build of the release (see
    prepare_app_image). The app's image tag only moves once the pull or build succeeds, so a failure leaves the running
    version untouched. Returns None for an app that doesn't follow releases, which the reload builds after the stop as
    it always has. Raises :class:`UpdateNotApplied`."""
    manifest = _parsed_update_manifest(repo_path)
    if manifest is None or not follows_releases(repo_url, manifest):
        return None
    try:
        return await asyncio.to_thread(
            prepare_app_image,
            app_name,
            repo_path,
            manifest,
            repo_url,
            config.temporary_data_dir,
            app_log_writer(app_name, config),
        )
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        raise UpdateNotApplied(str(e)) from e


def gate_update_review(
    app_id: str, repo_path: str, approve_new_permissions: bool, previous_manifest_raw: str | None = None
) -> UpdateReview | None:
    """The review the checked-out update still needs, or None if it can go ahead. Approving grants the permissions the
    update newly declares."""
    review = pending_update_review(app_id, repo_path, previous_manifest_raw)
    if review is None:
        return None
    if approve_new_permissions:
        for pg in review.new_permissions:
            grant_permission_v2(consumer_app_id=app_id, service_url=pg.service_url, grant_payload=pg.grant)
        return None
    return review


async def roll_back_update(repo_path: str, pre_sha: str | None, log: Callable[[str], None]) -> None:
    """Put the working tree back at the version the app is running, after an update that won't be applied, so the
    refused code doesn't linger on disk where a later plain reload (which is not gated, on the assumption the on-disk
    manifest matches the running one) would silently deploy it."""
    if not pre_sha:
        return
    try:
        await reset_hard(Path(repo_path), pre_sha)
    except Exception as e:  # noqa: BLE001
        # The refused version is left on disk, where a plain reload would deploy it, so make it visible to operators
        # as well as in the app's build log.
        logger.warning("failed to roll back refused update in {} to {}: {}", repo_path, pre_sha, e)
        log(f"WARNING: failed to roll back refused update to {pre_sha}: {e}")


async def stage_update(
    app_row: sqlite3.Row,
    config: Config,
    *,
    github_token: Callable[[], Awaitable[str]],
    pull_anonymously: bool = True,
    approve_new_permissions: bool = False,
) -> StagedUpdate:
    """Pull an app's upstream and get the version it should move to ready to run, without touching the running one.

    Pulls anonymously first (unless ``pull_anonymously`` is False), then, for a GitHub repo, with the token
    ``github_token`` returns. An app that follows releases moves to its newest release and has its image produced here.
    The update is held for review if it needs it, unless ``approve_new_permissions``. Progress goes to the app's build
    log.

    Raises :class:`UpdateNotApplied` or :class:`UpdateNeedsApproval`, both after rolling the checkout back. An
    :class:`OAuthRequired` from ``github_token`` propagates as is: a caller that can send the owner to authorize does,
    then calls this again with ``pull_anonymously=False``.
    """
    name = app_row["name"]
    repo_path = app_row["repo_path"]
    # The URL that selected this checkout, used throughout even if the owner edits the remote meanwhile: re-reading it
    # could turn off verification for code pulled from one of our repos.
    repo_url = app_row["repo_url"] or ""
    log = app_log_writer(name, config)
    log_file = app_log_path(name, config)

    if not repo_path or not os.path.isdir(os.path.join(repo_path, ".git")):
        raise UpdateNotApplied(
            "no git repository found to update. If this is a builtin app, git-based updates are not possible."
        )
    pre_sha: str | None = None
    try:
        pre_sha = await get_head_sha(Path(repo_path))
    except Exception as e:  # noqa: BLE001 — best-effort; rollback just won't run
        log(f"Could not read pre-pull HEAD sha: {e}")

    async def not_applied(reason: str) -> NoReturn:
        await roll_back_update(repo_path, pre_sha, log)
        raise UpdateNotApplied(reason)

    pull_ok, pull_err = False, None
    if pull_anonymously:
        log("Attempting git pull without github oauth")
        pull_ok, pull_err = await asyncio.to_thread(git_pull, repo_path, name, log_file=log_file, repo_url=repo_url)
    if not pull_ok and is_github_repo_url(repo_url):
        log("Attempting git pull with github oauth")
        try:
            token = await github_token()
        except OAuthRequired:
            log("No GitHub token available")
            raise
        except RuntimeError as e:
            await not_applied(f"secrets service unavailable: {e}")
        pull_ok, pull_err = await asyncio.to_thread(
            git_pull, repo_path, name, github_token=token, log_file=log_file, repo_url=repo_url
        )
    if not pull_ok:
        await not_applied(f"git pull failed: {pull_err}")

    try:
        release = await check_out_update_release(repo_path, repo_url)
    except UpdateNotApplied as e:
        await not_applied(str(e))
    if release is not None:
        log(f"Checked out release {release}")
    post_sha: str | None = None
    try:
        post_sha = await get_head_sha(Path(repo_path))
    except Exception as e:  # noqa: BLE001 — only describes the update
        log(f"Could not read updated HEAD sha: {e}")

    review = await asyncio.to_thread(
        gate_update_review, app_row["app_id"], repo_path, approve_new_permissions, app_row["manifest_raw"]
    )
    if review is not None:
        log(f"Update needs owner approval; not reloading. {review.describe()}")
        await roll_back_update(repo_path, pre_sha, log)
        raise UpdateNeedsApproval(review)

    # Produce a release's image now, so a failure leaves the running version untouched.
    try:
        prepared_image = await prepare_update_image(name, repo_path, repo_url, config)
    except UpdateNotApplied as e:
        await not_applied(str(e))
    return StagedUpdate(pre_sha=pre_sha, post_sha=post_sha, release=release, prepared_image=prepared_image)
