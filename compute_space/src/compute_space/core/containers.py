"""Container lifecycle using rootless Podman.

Every container runs under the unprivileged ``host`` user in podman's
default rootless user namespace.  Host bind mounts use ``:idmap`` so
container-root writes land on disk owned by the ``host`` user. Each app
sees only its own ``/data/...`` subdirectory unless it requests
``access_all_app_data``.

Security defaults: ``--cap-drop=ALL`` then re-add ``DEFAULT_CAPABILITIES``
(Docker's default set) plus anything the manifest requests from
``SAFE_CAPABILITIES``.  Devices restricted to ``SAFE_DEVICE_PATHS``.
``--security-opt=no-new-privileges=true``.

``OPENHOST_ROUTER_URL`` points at ``host.containers.internal`` (podman's
native host-gateway alias); ``host.docker.internal`` is also registered
via ``--add-host`` so existing Dockerfiles keep resolving.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import NoReturn
from typing import TextIO

import attr

from compute_space.core.ip import is_bindable
from compute_space.core.logging import logger
from compute_space.core.manifest import AppManifest
from compute_space.core.manifest import PortMapping

CONTAINER_ROOT = "/data"

# Env-var naming contract.  The project was renamed OpenHost -> Cloud in a
# Bottle; every OPENHOST_* variable stamped into an app container is now also
# exposed under BOTTLE_*.  The legacy names are kept indefinitely for backward
# compatibility.
LEGACY_ENV_PREFIX = "OPENHOST_"
ENV_PREFIX = "BOTTLE_"


def add_bottle_env_aliases(env: dict[str, str]) -> dict[str, str]:
    """Return ``env`` with a ``BOTTLE_``-prefixed twin for every ``OPENHOST_`` var.

    The rename from OpenHost to Cloud in a Bottle keeps the legacy
    ``OPENHOST_*`` names for compatibility while exposing the same values
    under ``BOTTLE_*``.  An already-present ``BOTTLE_*`` entry is never
    clobbered, so an explicit new-style value wins over the auto-alias.
    """
    aliased = dict(env)
    for key, value in env.items():
        if key.startswith(LEGACY_ENV_PREFIX):
            twin = ENV_PREFIX + key[len(LEGACY_ENV_PREFIX) :]
            aliased.setdefault(twin, value)
    return aliased


# Dummy-interface IP that the host kernel accepts as local; the router (and a
# container-facing CoreDNS view) bind here so pasta containers can reach host
# services via ``host.containers.internal``.  Created by ansible as the
# ``openhost0`` dummy interface.  Keep in sync with ansible/tasks/containers.yml
# and the openhost0 systemd-networkd unit.
CONTAINER_GATEWAY_IP = "10.200.0.1"

# Hostnames that reach the host gateway from inside an app container: podman's native alias plus the
# docker-compat alias (both registered via ``--add-host`` below), and loopback for network_host.  Apps
# reach the router's service proxy on one of these (see ``OPENHOST_ROUTER_URL`` in data.py); the
# subdomain proxy allows them so app→router calls aren't rejected as unknown hosts.
ROUTER_GATEWAY_HOST = "host.containers.internal"
_DOCKER_COMPAT_HOST = "host.docker.internal"
ROUTER_LOOPBACK_HOST = "127.0.0.1"
ROUTER_INTERNAL_HOSTS = frozenset({ROUTER_GATEWAY_HOST, _DOCKER_COMPAT_HOST, ROUTER_LOOPBACK_HOST})

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\([AB0-9]|\x1b[=>]|\x0f|\r")

# Prefix on RuntimeError messages when the build failure is a corrupted
# local build cache.  The HTTP layer uses this to show a "drop cache"
# remediation.
BUILD_CACHE_CORRUPT_MARKER = "[BUILD_CACHE_CORRUPT]"

# Docker's default capability set.  Matches Docker's implicit behaviour
# so debian-packaged daemons (tor, postgres, redis, nginx, …) that
# expect container-root to CHOWN image-layer files, bind low ports,
# setuid, etc. work without per-app manifest changes.  Confined to
# the userns; no host effect.
DEFAULT_CAPABILITIES: frozenset[str] = frozenset(
    {
        "CHOWN",
        "DAC_OVERRIDE",
        "FOWNER",
        "FSETID",
        "KILL",
        "NET_BIND_SERVICE",
        "SETFCAP",
        "SETGID",
        "SETPCAP",
        "SETUID",
        "SYS_CHROOT",
        "NET_RAW",
        "MKNOD",
        "AUDIT_WRITE",
    }
)

# Build-output fragments that indicate the local containers-storage
# cache is corrupt and can be fixed by pruning.  Narrow enough not to
# match normal build progress, registry pull failures, or missing-
# Dockerfile errors.
_BUILD_CACHE_CORRUPT_FRAGMENTS_UNCONDITIONAL = (
    "storage-driver errored",
    "layer not known",
    # buildah aborts a build step when the overlay layer it just tried to
    # mount is unusable (see _OVERLAY_LINK_CORRUPT_RE) and then reports the
    # discarded build container as "identifier is not a container".
    "identifier is not a container",
)

# The "missing local layer blob" error from containers-storage.  The
# full "content digest" prefix rules out registry-side "not found"
# errors that happen to mention a sha256 digest.
_MISSING_LAYER_RE = re.compile(r"content digest sha256:[0-9a-f]+:\s*not found", re.IGNORECASE)

# containers-storage overlay corruption: when a layer's short-name "link"
# file is empty or missing, the overlay driver assembles a lowerdir that
# resolves to the bare `overlay`/`overlay/l` directory, and the mount
# fails with `readlink <...>/overlay[/l]: invalid argument` — at build
# time ("mounting new container") or at container start.  Retrying reuses
# the same corrupt cached layer, so only a cache prune fixes it.
# Requiring "readlink", "overlay" and "invalid argument" on one line keeps
# this from matching unrelated readlink/EINVAL noise.
_OVERLAY_LINK_CORRUPT_RE = re.compile(r"readlink .*overlay.*: invalid argument", re.IGNORECASE)


def _is_build_cache_corrupt_line(line: str) -> bool:
    if any(frag in line for frag in _BUILD_CACHE_CORRUPT_FRAGMENTS_UNCONDITIONAL):
        return True
    return bool(_MISSING_LAYER_RE.search(line) or _OVERLAY_LINK_CORRUPT_RE.search(line))


def app_build_log_path(app_name: str, temp_data_dir: str) -> str:
    return os.path.join(app_log_dir(app_name, temp_data_dir), "docker.log")


def app_log_dir(app_name: str, temp_data_dir: str) -> str:
    """Router-owned logs must not be placed in a directory mounted into an app."""
    return os.path.join(temp_data_dir, "app_logs", app_name)


def ensure_log_dir(log_file: str) -> None:
    with _log_directory(log_file, create=True):
        pass


@contextmanager
def _log_directory(log_file: str, *, create: bool = False) -> Iterator[int]:
    """Open the directory holding ``log_file``, one component at a time, so a directory swapped in after a check cannot redirect a later open.

    Each component is opened without following symlinks, so a symlink at any level is refused.
    The directories above the last one are only passed through, so they are opened with
    ``O_PATH``, which needs no more permission than looking through them by path does. Only
    the last directory, the one files are opened and listed in, needs to be readable.
    """
    # ``..`` is refused rather than collapsed: collapsing is text manipulation, while the
    # kernel resolves ``..`` against what a symlink points at, so the two can name different
    # directories and logs would end up somewhere other code never looks. The configured
    # data directory is checked for ``..`` when it is loaded, so this is not reached for it.
    directory = Path(log_file).parent
    parts = directory.parts[bool(directory.anchor) :]
    if ".." in parts:
        raise ValueError(f"Log path cannot contain '..': {log_file}")
    fd = os.open(directory.anchor or ".", _TRAVERSE_FLAGS)
    try:
        for part in parts:
            child = _open_component(fd, part, create=create)
            os.close(fd)
            fd = child
        # Opening a readable descriptor relative to an O_PATH descriptor needs Linux 6.8 or
        # later. Where that is not possible the last directory is opened as it was before,
        # by walking to it with readable descriptors, which needs every directory above it
        # to be readable as well.
        try:
            last = os.open(".", _READ_FLAGS, dir_fd=fd)
        except OSError as e:
            # Only a kernel that cannot use an O_PATH descriptor this way, reported as a bad
            # descriptor, falls back. A directory that is missing or cannot be read is an
            # error to pass on, not something to reach by another route.
            if e.errno != errno.EBADF:
                raise
            last = _open_readable_walk(directory)
        os.close(fd)
        fd = last
        yield fd
    finally:
        os.close(fd)


# Linux is what the router runs on. Elsewhere these may be missing, and this module is
# imported by nearly everything, so a missing one must not stop the import: there the
# directories above the last one are opened readable, as the last one always is.
_TRAVERSE_FLAGS = os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_PATH", os.O_RDONLY)
_READ_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)


def _open_component(parent_fd: int, part: str, *, create: bool) -> int:
    """Open ``part`` inside the directory open as ``parent_fd``, creating ``part`` as a private directory if asked.

    ``parent_fd`` is left open whether this succeeds or fails: the caller owns it, and
    closes it, so that a walk that stops partway leaves nothing open and does not close
    anything twice.
    """
    try:
        return os.open(part, _TRAVERSE_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(part, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass  # Concurrent creation; the open below still checks the type.
        return os.open(part, _TRAVERSE_FLAGS, dir_fd=parent_fd)


def _open_readable_walk(directory: Path) -> int:
    """Open ``directory`` by walking to it with readable descriptors, for a kernel that cannot open relative to an O_PATH descriptor."""
    fd = os.open(directory.anchor or ".", _READ_FLAGS)
    try:
        for part in directory.parts[bool(directory.anchor) :]:
            child = os.open(part, _READ_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def log_dir_fd(log_dir: str, *, create: bool = False) -> Iterator[int]:
    """Hold an app's log directory open, refusing symlinks anywhere in the path.

    Operations that act on the directory itself (removing or renaming it) must keep
    this handle open for the whole operation and work relative to it, because the
    removal and rename helpers that take paths resolve those paths again.
    """
    dummy_log = os.path.join(log_dir, "docker.log")
    with _log_directory(dummy_log, create=create) as log_fd:
        yield log_fd


def open_text_log(log_file: str) -> TextIO:
    """Open a router log for append without following symlinks or blocking on a FIFO."""
    with _log_directory(log_file, create=True) as log_fd:
        fd = os.open(
            os.path.basename(log_file),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=log_fd,
        )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing non-regular log file: {log_file}")
        return os.fdopen(fd, "a")
    except BaseException:
        os.close(fd)
        raise


def open_read_log(log_file: str) -> int:
    """Return a regular log fd anchored to its router-owned directory, never a symlink."""
    with _log_directory(log_file) as log_fd:
        fd = os.open(os.path.basename(log_file), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=log_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing non-regular log file: {log_file}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def append_text_log(log_file: str, text: str) -> None:
    """Append only to regular files, never to symlinks or device nodes."""
    with open_text_log(log_file) as f:
        f.write(text)


def _append_log(app_name: str, temp_data_dir: str, text: str) -> None:
    append_text_log(app_build_log_path(app_name, temp_data_dir), text)


_MAX_LOG_FILES = 5


def log_timestamp(log_file: str) -> str | None:
    """Return a timestamp string from a log file's mtime, or None if the file is absent/empty."""
    try:
        with _log_directory(log_file) as log_fd:
            info = os.stat(os.path.basename(log_file), dir_fd=log_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Refusing non-regular log file: {log_file}")
    if info.st_size == 0:
        return None
    return datetime.fromtimestamp(info.st_mtime, tz=UTC).strftime("%Y%m%d_%H%M%S")


def archive_old_log(log_file: str, ts: str | None = None) -> None:
    """Rename an existing log file with a timestamp suffix, pruning oldest if over limit.

    ts is used as the suffix when provided (so multiple files from the same
    session share a timestamp).  Falls back to the file's own mtime.
    """
    try:
        with _log_directory(log_file) as log_fd:
            name = os.path.basename(log_file)
            info = os.stat(name, dir_fd=log_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"Refusing non-regular log file: {log_file}")
            if info.st_size == 0:
                return
            if ts is None:
                ts = datetime.fromtimestamp(info.st_mtime, tz=UTC).strftime("%Y%m%d_%H%M%S")
            os.rename(name, f"{name}.{ts}", src_dir_fd=log_fd, dst_dir_fd=log_fd)
            # Only real archived logs count towards the limit, so a stray symlink or
            # directory sharing the prefix cannot push a real archive out early.
            archived = []
            for entry in os.listdir(log_fd):
                try:
                    info = os.stat(entry, dir_fd=log_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if entry.startswith(name + ".") and stat.S_ISREG(info.st_mode):
                    archived.append(entry)
            for old in sorted(archived)[:-_MAX_LOG_FILES]:
                try:
                    os.unlink(old, dir_fd=log_fd)
                except FileNotFoundError:
                    pass
    except FileNotFoundError:
        return


def rename_log_dir(parent_fd: int, old_name: str, new_name: str) -> None:
    """Rename a log directory inside the directory open as ``parent_fd``, unless ``new_name`` exists.

    This is a single step that either renames or finds the new name taken, so there is no gap
    between checking for the new name and using it.  ``os.rename`` would instead silently
    replace an empty directory that appeared under the new name in between.
    """
    result = _renameat2()(
        ctypes.c_int(parent_fd),
        old_name.encode(),
        ctypes.c_int(parent_fd),
        new_name.encode(),
        ctypes.c_uint(_RENAME_NOREPLACE),
    )
    if result != 0:
        errno_ = ctypes.get_errno()
        raise OSError(errno_, os.strerror(errno_), new_name)


_RENAME_NOREPLACE = 1


def _renameat2() -> Callable[..., int]:
    # Looked up when a rename is asked for rather than when this module is imported:
    # this module is imported everywhere, and a libc without renameat2 (macOS, musl)
    # must not stop the router from starting over a rename it may never perform.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        return libc.renameat2
    except AttributeError:
        raise OSError(errno.ENOSYS, "renaming without replacing an existing directory is not supported here") from None


def _is_build_cache_corrupt(output: str) -> bool:
    return any(_is_build_cache_corrupt_line(line) for line in output.splitlines())


def _raise_if_build_cache_corrupt(output: str) -> None:
    """Raise a tagged RuntimeError if ``output`` matches a cache-corruption pattern."""
    if _is_build_cache_corrupt(output):
        raise RuntimeError(f"{BUILD_CACHE_CORRUPT_MARKER} Container build cache is corrupted.")


def _raise_build_failed(output: str, returncode: int) -> NoReturn:
    """Raise a tagged RuntimeError for corrupt cache or a truncated build failure."""
    _raise_if_build_cache_corrupt(output)
    lines = [line for line in output.splitlines() if line]
    tail = lines[-1] if lines else ""
    tail = "..." + tail[-150:] if len(tail) > 150 else tail
    raise RuntimeError(f"Container build failed (exit code {returncode}):\n{tail}")


def build_image(
    app_name: str,
    repo_path: str,
    dockerfile_rel_path: str,
    temp_data_dir: str | None = None,
    memory_mb: int | None = None,
) -> str:
    """Build the container image for an app.  Returns the image tag.

    ``memory_mb`` caps the memory available to the build via podman's
    ``--memory`` flag; None leaves the build unconstrained.
    """
    image_tag = app_image_tag(app_name)
    dockerfile_path = os.path.join(repo_path, dockerfile_rel_path)
    cmd = [
        "podman",
        "build",
        "-t",
        image_tag,
        "-f",
        dockerfile_path,
    ]
    if memory_mb is not None:
        # Cap build RAM at the app's declared limit for isolation. --memory-swap
        # is the combined memory+swap ceiling; setting it equal to --memory
        # gives the build zero swap, so it stays within memory_mb or OOMs rather
        # than spilling onto host swap. (Left unset, podman would default it to
        # 2*memory, allowing memory_mb of swap.)
        cmd.append(f"--memory={memory_mb}m")
        cmd.append(f"--memory-swap={memory_mb}m")
    cmd.append(repo_path)
    logger.info("Building container image: {}", " ".join(cmd))

    if temp_data_dir:
        _append_log(app_name, temp_data_dir, f"=== Building image: {image_tag} ===\n")

    if temp_data_dir:
        # Stream build output line-by-line so the dashboard can show progress.
        build_output = ""
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    build_output += line
                    _append_log(app_name, temp_data_dir, line)
                proc.wait(timeout=300)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.warning("Build process {} did not exit within 5s of SIGKILL", proc.pid)
                raise
        if proc.returncode != 0:
            _raise_build_failed(build_output, proc.returncode)
    else:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            combined = result.stdout + result.stderr
            _raise_build_failed(combined, result.returncode)

    if temp_data_dir:
        _append_log(app_name, temp_data_dir, "=== Build complete ===\n\n")

    return image_tag


def _bind_mount_arg(host_path: str, container_path: str, *, read_only: bool = False) -> str:
    """Render a ``-v`` value with ``:idmap`` (or ``:ro,idmap`` for read-only)."""
    options = "ro,idmap" if read_only else "idmap"
    return f"{host_path}:{container_path}:{options}"


def app_data_dir(data_dir: str, app_name: str) -> str:
    """Host path of an app's persistent ``app_data`` directory, under ``Config.persistent_data_dir``."""
    return os.path.join(data_dir, "app_data", app_name)


def app_temp_data_dir(temp_data_dir: str, app_name: str) -> str:
    """Host path of an app's ``app_temp_data`` directory, under ``Config.temporary_data_dir``."""
    return os.path.join(temp_data_dir, "app_temp_data", app_name)


# Prefix of every app container and image name.  Read at call time, not import time.
APP_NAME_PREFIX = "openhost-"


def app_container_name(app_name: str) -> str:
    """Name of the podman container an app runs in."""
    return f"{APP_NAME_PREFIX}{app_name}"


def app_image_tag(app_name: str) -> str:
    """Tag of the image built for an app."""
    return f"{APP_NAME_PREFIX}{app_name}:latest"


def run_container(
    app_name: str,
    image_tag: str,
    manifest: AppManifest,
    local_port: int,
    env_vars: dict[str, str],
    data_dir: str,
    temp_data_dir: str,
    archive_dir: str,
    port_mappings: list[PortMapping] | None = None,
) -> str:
    """Start a detached container for an app.  Returns the container ID."""
    host_app_data_dir = app_data_dir(data_dir, app_name)
    app_temp_dir = app_temp_data_dir(temp_data_dir, app_name)
    app_archive_dir = os.path.join(archive_dir, app_name)
    container_name = app_container_name(app_name)

    wants_all_app_data = manifest.access_all_app_data

    has_app_data = manifest.app_data or manifest.sqlite_dbs or wants_all_app_data
    has_app_temp = manifest.app_temp_data or wants_all_app_data
    has_app_archive = manifest.app_archive or wants_all_app_data

    c_app_data = f"{CONTAINER_ROOT}/app_data/{app_name}"
    c_app_temp = f"{CONTAINER_ROOT}/app_temp_data/{app_name}"
    c_app_archive = f"{CONTAINER_ROOT}/app_archive/{app_name}"

    # Translate host paths in env vars to their in-container equivalents.
    container_env = {}
    for key, value in env_vars.items():
        if key.startswith("OPENHOST_SQLITE_"):
            rel_path = os.path.relpath(value, host_app_data_dir)
            container_env[key] = os.path.join(c_app_data, rel_path)
        elif key == "OPENHOST_APP_DATA_DIR":
            container_env[key] = c_app_data
        elif key == "OPENHOST_APP_TEMP_DIR":
            container_env[key] = c_app_temp
        elif key == "OPENHOST_APP_ARCHIVE_DIR":
            container_env[key] = c_app_archive
        else:
            container_env[key] = value

    cmd = [
        "podman",
        "run",
        "-d",
        "--name",
        container_name,
        "--hostname",
        container_name,
    ]

    if manifest.network_host:
        # Host networking: the container shares the host's full network
        # namespace.  Required for apps that do IP forwarding (VPN servers
        # like WireGuard) because pasta can only proxy individual TCP/UDP
        # connections, not forwarded/routed packets from a tunnel interface.
        # Port publishing is unnecessary (the container binds directly on
        # the host), as are --add-host entries (the host's /etc/hosts and
        # DNS are used directly).
        #
        # WARNING: this disables ALL network isolation.  The container can
        # reach any port on the host including other apps' loopback ports.
        logger.warning("App {} uses network_host — all network isolation is disabled", app_name)
        cmd.append("--network=host")
    else:
        cmd.extend(
            [
                "-p",
                f"127.0.0.1:{local_port}:{manifest.container_port}",
                # host.docker.internal kept for compatibility with existing apps.
                f"--add-host={_DOCKER_COMPAT_HOST}:host-gateway",
                f"--add-host={ROUTER_GATEWAY_HOST}:host-gateway",
            ]
        )
        # Point the container's resolver at the container-facing CoreDNS view
        # bound on the gateway.  That view answers `*.zone_domain` with the
        # gateway IP (where Caddy is reachable) and forwards everything else
        # upstream.  This is what makes "hairpin" access to sibling apps' public
        # HTTPS URLs work: pasta otherwise gives the container the host's public
        # IP as a *local* address, so a connection to `app.zone` (public IP)
        # never leaves the container netns and is refused.  Resolving to the
        # gateway instead sends it to Caddy, which terminates the real zone cert
        # by SNI and applies normal routing/auth.  network_host apps are
        # excluded: they share the host netns and use the host's resolver
        # directly.
        #
        # Only when that view is actually being served, which is gated on the
        # same probe (see start.py's _hairpin_gateway_ip).  In dev/CI, and on
        # macOS, nothing creates the openhost0 dummy interface, and a container
        # pointed at a resolver that isn't there has no DNS at all.
        if is_bindable(CONTAINER_GATEWAY_IP):
            cmd.extend(["--dns", CONTAINER_GATEWAY_IP])

    # max-file is not supported by podman's k8s-file driver; archiving is
    # handled by the reload route before run_container is called.
    # max-size=1mb is kept as a safety net against unbounded growth between reloads.
    # Podman opens ``path`` by name when the container starts, not through an fd, so this
    # open only shows the file is a regular one rather than a symlink at this moment; it
    # does not cover what Podman resolves later.  That rests on the log directory being
    # outside every directory mounted into an app, so app code cannot swap the file in
    # between.
    container_log_file = os.path.join(app_log_dir(app_name, temp_data_dir), "container.log")
    os.makedirs(app_temp_dir, exist_ok=True)
    with open_text_log(container_log_file):
        pass

    cmd.extend(
        [
            f"--memory={manifest.memory_mb}m",
            f"--cpus={manifest.cpu_cores}",
            "--restart=unless-stopped",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges=true",
            "--log-driver=k8s-file",
            f"--log-opt=path={container_log_file}",
            "--log-opt=max-size=1mb",
        ]
    )
    if manifest.shm_mb > 0:
        cmd.append(f"--shm-size={manifest.shm_mb}m")
    for cap in sorted(DEFAULT_CAPABILITIES):
        cmd.extend(["--cap-add", cap])

    if wants_all_app_data:
        # Mount the permanent and temporary parent dirs for all apps.
        cmd.extend(["-v", _bind_mount_arg(os.path.join(data_dir, "app_data"), f"{CONTAINER_ROOT}/app_data")])
        cmd.extend(
            [
                "-v",
                _bind_mount_arg(
                    os.path.join(temp_data_dir, "app_temp_data"),
                    f"{CONTAINER_ROOT}/app_temp_data",
                ),
            ]
        )
    else:
        if has_app_data:
            cmd.extend(["-v", _bind_mount_arg(host_app_data_dir, c_app_data)])
        if has_app_temp:
            cmd.extend(["-v", _bind_mount_arg(app_temp_dir, c_app_temp)])

    if wants_all_app_data:
        # Cross-app access is permissive — skip the archive mount when
        # the tier isn't configured rather than refusing to start.
        if os.path.isdir(archive_dir):
            cmd.extend(["-v", _bind_mount_arg(archive_dir, f"{CONTAINER_ROOT}/app_archive")])
    elif has_app_archive:
        cmd.extend(["-v", _bind_mount_arg(app_archive_dir, c_app_archive)])

    # Structured port mappings: bind TCP+UDP on 0.0.0.0.  host_port
    # values below UNPRIVILEGED_PORT_FLOOR are rejected at manifest
    # parse time so these binds always succeed.
    # With --network=host, port publishing is skipped (container binds
    # directly on the host's interfaces).
    if port_mappings and not manifest.network_host:
        for pm in port_mappings:
            cmd.extend(["-p", f"0.0.0.0:{pm.host_port}:{pm.container_port}/tcp"])
            cmd.extend(["-p", f"0.0.0.0:{pm.host_port}:{pm.container_port}/udp"])

    # Skip caps already in the baseline to keep the argv clean.
    for cap in manifest.capabilities:
        if cap not in DEFAULT_CAPABILITIES:
            cmd.extend(["--cap-add", cap])

    for device in manifest.devices:
        cmd.extend(["--device", device])

    if manifest.network_host:
        # Tell the app which port the router expects it on.  With host
        # networking the container can't use its manifest port if it
        # conflicts with other host services, so it should bind on this
        # allocated port instead.
        container_env["OPENHOST_LOCAL_PORT"] = str(local_port)

    # Expose every var under both the legacy OPENHOST_ name and the new
    # BOTTLE_ name.  Done here (after host->container path translation and
    # after LOCAL_PORT is set) so the twins carry the final container values.
    container_env = add_bottle_env_aliases(container_env)

    for key, value in container_env.items():
        cmd.extend(["-e", f"{key}={value}"])

    if manifest.container_command:
        cmd.append(image_tag)
        cmd.extend(manifest.container_command.split())
    else:
        cmd.append(image_tag)

    logger.info("Running container: {}", " ".join(cmd))
    _append_log(app_name, temp_data_dir, f"=== Starting container: {container_name} ===\n")

    # Remove any stale container with the same name so podman run doesn't
    # fail with a name conflict.
    subprocess.run(
        ["podman", "rm", "-f", container_name],
        capture_output=True,
        timeout=30,
    )

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        _append_log(app_name, temp_data_dir, f"ERROR: {result.stderr}\n")
        raise RuntimeError(f"Container start failed:\n{result.stderr}")

    container_id = result.stdout.strip()
    _append_log(app_name, temp_data_dir, f"Container started: {container_id[:12]}\n\n")
    return container_id


def stop_container(container_id: str) -> None:
    """Stop and remove a container by ID or name.  Idempotent.

    Gives the container 10s to exit gracefully (SIGTERM via ``podman stop
    -t 10``).  If that times out or fails, escalates to ``podman kill``
    (SIGKILL) before removing.
    """
    try:
        result = subprocess.run(
            ["podman", "stop", "-t", "10", container_id],
            capture_output=True,
            timeout=20,
        )
        if result.returncode != 0:
            logger.warning("podman stop {} exited {}, escalating to kill", container_id, result.returncode)
            subprocess.run(["podman", "kill", container_id], capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        logger.warning("podman stop {} timed out, escalating to kill", container_id)
        subprocess.run(["podman", "kill", container_id], capture_output=True, timeout=10)
    subprocess.run(["podman", "rm", "-f", container_id], capture_output=True, timeout=30)


def container_exists(name_or_id: str) -> bool:
    """Return whether podman has a container with this name or ID.  Never raises."""
    try:
        result = subprocess.run(["podman", "container", "exists", name_or_id], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def stop_app_process(app_row: sqlite3.Row) -> None:
    """Stop the running process for an app.  Does not update the database."""
    try:
        if app_row["container_id"]:
            stop_container(app_row["container_id"])
    except Exception as e:
        logger.warning("Error stopping app {}: {}", app_row["name"], e)


def remove_image(app_name: str) -> None:
    """Remove the image built for an app.  Idempotent."""
    image_tag = app_image_tag(app_name)
    subprocess.run(["podman", "rmi", image_tag], capture_output=True, timeout=30)


def image_exists(image_tag: str) -> bool:
    """Return whether podman has a usable local image with this tag."""
    try:
        result = subprocess.run(
            ["podman", "image", "exists", image_tag],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def container_image_storage_bytes() -> tuple[int | None, int | None]:
    """Return ``(total, reclaimable)`` bytes from ``podman system df``; either value may be ``None``."""
    try:
        result = subprocess.run(
            ["podman", "system", "df", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return None, None
        for row in json.loads(result.stdout):
            if row.get("Type") == "Images":
                try:
                    total = int(row["RawSize"])
                except (KeyError, TypeError, ValueError):
                    total = None
                try:
                    reclaimable = int(row["RawReclaimable"])
                except (KeyError, TypeError, ValueError):
                    reclaimable = None
                return total, reclaimable
        return None, None
    except Exception as e:
        logger.warning("Could not query podman image storage size: {}", e)
        return None, None


def app_container_writable_layer_bytes() -> dict[str, int]:
    """Return ``{app_name: bytes}`` of each app container's writable layer (files written inside the container).

    Empty if podman is unavailable. Slow on large layers: podman walks each one.
    """
    prefix = app_container_name("")
    try:
        result = subprocess.run(
            ["podman", "ps", "--all", "--size", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            logger.warning("podman ps --size failed: {}", result.stderr.strip())
            return {}
        sizes: dict[str, int] = {}
        for row in json.loads(result.stdout):
            rw = (row.get("Size") or {}).get("rwSize")
            if not isinstance(rw, int):
                continue
            for name in row.get("Names") or []:
                if name.startswith(prefix):
                    sizes[name.removeprefix(prefix)] = rw
        return sizes
    except Exception as e:
        logger.warning("Could not query podman container sizes: {}", e)
        return {}


def _podman_container_ids(*extra_args: str) -> set[str]:
    cmd = ["podman", "ps", "--all", "--quiet", "--no-trunc", *extra_args]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError((result.stdout + result.stderr).strip() or "podman ps failed")
    return set(result.stdout.split())


def _remove_build_containers() -> None:
    """Remove buildah working containers left behind by interrupted builds.

    ``podman build`` only removes its per-step working containers when it exits cleanly. Ones left by a killed
    build are listed only by ``podman ps --external``, are never cleaned up, and pin their images and writable
    layers, so ``podman image prune`` can neither remove those images nor reclaim the space. A build that is
    running right now also has such containers, so it fails and must be retried.
    """
    build_container_ids = _podman_container_ids("--external") - _podman_container_ids()
    if not build_container_ids:
        return
    logger.info("Removing {} leftover build containers", len(build_container_ids))
    cmd = ["podman", "rm", "--force", *sorted(build_container_ids)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError((result.stdout + result.stderr).strip() or "podman rm failed")


def drop_docker_build_cache() -> str:
    """Reclaim container-engine disk space via ``podman image prune``.

    Removes every unused image (including stopped-app images, which
    will be rebuilt on next deploy) plus dangling intermediate layers.
    Does not reclaim ``RUN --mount=type=cache`` build mounts.  The
    function and HTTP endpoint path retain "docker" in their names
    for external API compatibility.
    """
    _remove_build_containers()
    cmd = ["podman", "image", "prune", "--all", "--force"]
    logger.info("Dropping container build cache: {}", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise RuntimeError(output or "podman image prune failed")
    return output


def prune_dangling_images() -> str:
    """Remove only dangling (untagged) images via ``podman image prune``.

    Unlike ``drop_docker_build_cache``, this omits ``--all``, so it removes
    only the untagged image layers left behind when an app is rebuilt (each
    rebuild re-tags ``openhost-{app}:latest``, orphaning the previous image).
    Tagged images for stopped apps are kept, so nothing has to be rebuilt on
    next start.  This makes it safe to run unconditionally on a schedule.

    Returns podman's combined output.  Raises ``RuntimeError`` on failure so
    the caller can log it; the periodic thread swallows that so a transient
    podman error never kills the loop.
    """
    cmd = ["podman", "image", "prune", "--force"]
    logger.info("Pruning dangling container images: {}", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise RuntimeError(output or "podman image prune failed")
    return output


# A Cloud in a Bottle app image is always tagged ``openhost-{app_name}:latest`` (see
# ``build_image``).  podman reports the tag fully qualified, e.g.
# ``localhost/openhost-{app_name}:latest``.  This matches that form and pulls
# out the app name.  App names are DNS-label-like (see core.app_id), so the
# capture group is deliberately permissive and validated by the caller against
# the apps DB rather than by a strict name regex here.
def _image_tag_re() -> re.Pattern[str]:
    return re.compile(rf"^(?:localhost/)?{re.escape(APP_NAME_PREFIX)}(?P<app_name>.+):latest$")


def parse_openhost_image_app_name(tag: str) -> str | None:
    """Return the app name for an ``openhost-{name}:latest`` tag, else None.

    Only Cloud in a Bottle app images are matched; any other repo tag (base images an
    app FROMs, unrelated tags) returns None so it is never a prune candidate.
    """
    match = _image_tag_re().match(tag)
    return match.group("app_name") if match else None


@attr.s(auto_attribs=True, frozen=True)
class OpenHostImage:
    """A tagged Cloud in a Bottle app image as reported by ``podman images``."""

    image_id: str
    app_name: str
    created_epoch: int  # unix seconds


def list_openhost_images() -> list[OpenHostImage]:
    """List tagged Cloud in a Bottle app images (``openhost-{name}:latest``).

    Parses ``podman images --format json``.  Only images whose tag matches the
    Cloud in a Bottle app scheme are returned; dangling (untagged) images and unrelated
    repos are skipped.  Returns an empty list when podman is unavailable or its
    output can't be parsed, so a transient error degrades to "prune nothing"
    rather than raising.
    """
    try:
        result = subprocess.run(
            ["podman", "images", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            logger.warning("podman images failed (exit {}): {}", result.returncode, result.stderr.strip())
            return []
        rows = json.loads(result.stdout) or []
    except Exception as e:
        logger.warning("Could not list podman images: {}", e)
        return []

    images: list[OpenHostImage] = []
    for row in rows:
        image_id = row.get("Id")
        # podman may report "Created" as unix seconds (int) and/or "CreatedAt"
        # as a string; prefer the numeric field.
        created = row.get("Created")
        if not isinstance(created, int):
            continue
        # A single image id can carry several tags (Names/RepoTags).  Match any
        # that is a Cloud in a Bottle app tag; one physical image mapping to two app
        # names is not expected, but handle each tag independently.
        names = row.get("Names") or row.get("RepoTags") or []
        if not isinstance(names, list):
            continue
        for name in names:
            if not isinstance(name, str):
                continue
            app_name = parse_openhost_image_app_name(name)
            if app_name is not None and isinstance(image_id, str):
                images.append(OpenHostImage(image_id=image_id, app_name=app_name, created_epoch=created))
    return images


def remove_image_by_id(image_id: str) -> bool:
    """Force-remove an image by id.  Returns True on success, False otherwise.

    Uses ``podman rmi --force`` by id (not tag) so it targets exactly the image
    we decided to prune, even if the tag moved in the meantime.  ``--force``
    covers the (unexpected) case of a lingering container reference; a failure
    is logged and swallowed so one bad removal can't abort a sweep.
    """
    result = subprocess.run(["podman", "rmi", "--force", image_id], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        logger.warning("Failed to remove image {}: {}", image_id, (result.stdout + result.stderr).strip())
        return False
    return True


def is_container_running(container_id: str) -> bool:
    """Return True iff podman reports the container's ``State.Status`` as ``running``.

    Any error (missing binary, timeout, nonzero exit, unknown container) maps
    to False.  Never raises; unexpected errors are logged at WARNING.
    """
    try:
        result = subprocess.run(
            ["podman", "inspect", "--format", "{{.State.Status}}", container_id],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return False
    except subprocess.TimeoutExpired:
        logger.warning("podman inspect timed out after 10s for {}", container_id)
        return False
    except OSError as e:
        logger.warning("podman inspect failed for {} with OSError: {}", container_id, e)
        return False
    if result.returncode != 0:
        return False
    return result.stdout.strip() == "running"


def get_docker_logs(
    app_name: str,
    temp_data_dir: str,
    container_id: str | None = None,
    tail: int = 10000,
) -> str:
    """Full build log followed by the tail of podman container logs (ANSI-stripped)."""
    parts = []

    log_file = app_build_log_path(app_name, temp_data_dir)
    try:
        with os.fdopen(open_read_log(log_file)) as f:
            parts.append(f.read())
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("Could not read build log {}: {}", log_file, e)

    if container_id:
        try:
            result = subprocess.run(
                ["podman", "logs", "--tail", str(tail), container_id],
                capture_output=True,
                text=True,
                timeout=10,
            )
            combined = (result.stdout + result.stderr).strip()
            if combined:
                combined = _ANSI_RE.sub("", combined)
                parts.append("=== Container logs ===\n" + combined)
        except subprocess.TimeoutExpired:
            logger.warning("podman logs timed out after 10s for {}", container_id)
        except OSError as e:
            logger.warning("podman logs failed for {} with OSError: {}", container_id, e)

    return "\n".join(parts) if parts else ""
