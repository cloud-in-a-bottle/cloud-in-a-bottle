import asyncio
import hashlib
import os
import secrets
import sqlite3
import subprocess
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import attr
from litestar import MediaType
from litestar import Response
from litestar import Router
from litestar import delete
from litestar import get
from litestar import post
from litestar.background_tasks import BackgroundTask
from litestar.di import NamedDependency
from litestar.exceptions import InternalServerException
from litestar.exceptions import ServiceUnavailableException
from litestar.exceptions import ValidationException
from litestar.openapi import ResponseSpec
from litestar.params import FromPath
from litestar.params import FromQuery

from compute_space import OPENHOST_PROJECT_DIR
from compute_space.config import Config
from compute_space.core.auth.security_audit import ListeningPort
from compute_space.core.auth.security_audit import external_ports
from compute_space.core.auth.security_audit import is_sshd_active
from compute_space.core.auth.security_audit import list_listening_ports
from compute_space.core.containers import drop_docker_build_cache
from compute_space.core.diagnostics import PlatformDiagnostics
from compute_space.core.diagnostics import ResourceUsage
from compute_space.core.diagnostics import collect_platform_diagnostics
from compute_space.core.diagnostics import collect_resource_usage
from compute_space.core.git_ops import get_branch_name
from compute_space.core.git_ops import get_head_sha
from compute_space.core.git_ops import is_dirty
from compute_space.core.logging import get_log_path
from compute_space.core.storage import UsageSnapshot
from compute_space.core.storage import get_usage_snapshot
from compute_space.core.storage import is_guard_paused
from compute_space.core.storage import refresh_usage_snapshot
from compute_space.core.storage import set_guard_paused
from compute_space.core.system_agent.client import SystemAgentError
from compute_space.core.system_agent.client import system_agent_reset_restart_limit_sync
from compute_space.core.updates import PROCESS_GENERATION
from compute_space.core.updates import is_shutdown_pending
from compute_space.core.updates import trigger_restart
from compute_space.web.auth.auth import require_owner_auth

DEFAULT_TOKEN_EXPIRY_HOURS: float = 8.0


# ─── attrs models ──────────────────────────────────────────────────────────


@attr.s(auto_attribs=True, frozen=True)
class ApiToken:
    id: int
    name: str
    expires_at: str | None
    created_at: str
    expired: bool


@attr.s(auto_attribs=True, frozen=True)
class CreateTokenRequest:
    """Body for ``POST /api/tokens``.  ``expiry_hours`` is a string so the
    sentinel ``"never"`` (= no expiry) and a numeric value share one field
    without forcing the JS client to send different keys."""

    name: str
    expiry_hours: str | None = None


@attr.s(auto_attribs=True, frozen=True)
class CreatedToken:
    token: str
    name: str
    expires_at: str | None


@attr.s(auto_attribs=True, frozen=True)
class OkResponse:
    ok: bool


@attr.s(auto_attribs=True, frozen=True)
class HealthOk:
    status: str  # "ok"
    generation: str = PROCESS_GENERATION


@attr.s(auto_attribs=True, frozen=True)
class HealthRestarting:
    status: str  # "restarting"
    generation: str = PROCESS_GENERATION


@attr.s(auto_attribs=True, frozen=True)
class ListeningPortsResponse:
    ports: list[ListeningPort]
    # True when the port list could not be enumerated at all (e.g. ``ss`` failed),
    # as opposed to no ports surviving the external-interface filter.
    enumeration_failed: bool


@attr.s(auto_attribs=True, frozen=True)
class ToggleStorageGuardRequest:
    paused: bool


@attr.s(auto_attribs=True, frozen=True)
class StorageGuardResponse:
    guard_paused: bool


@attr.s(auto_attribs=True, frozen=True)
class SshStatusResponse:
    ssh_enabled: bool


@attr.s(auto_attribs=True, frozen=True)
class DropCacheOk:
    ok: bool  # always True
    output: str


@attr.s(auto_attribs=True, frozen=True)
class VersionInfo:
    """Git info for the running Cloud in a Bottle checkout. ``branch`` is None when HEAD is detached.
    ``sha`` is empty when the install isn't a git checkout (e.g. tarball deploys)."""

    branch: str | None
    sha: str
    short_sha: str
    dirty: bool


# ─── API Tokens ────────────────────────────────────────────────────────────


def list_api_tokens(db: sqlite3.Connection) -> list[ApiToken]:
    rows = db.execute("SELECT id, name, expires_at, created_at FROM api_tokens ORDER BY created_at DESC").fetchall()
    now = datetime.now(UTC)
    tokens: list[ApiToken] = []
    for r in rows:
        has_expiry = bool(r["expires_at"])
        expired = has_expiry and datetime.fromisoformat(r["expires_at"]) < now
        tokens.append(
            ApiToken(
                id=r["id"],
                name=r["name"],
                expires_at=r["expires_at"] or None,
                created_at=r["created_at"],
                expired=expired,
            )
        )
    return tokens


@get("/api/tokens", guards=[require_owner_auth])
async def api_tokens_list(db: NamedDependency[sqlite3.Connection]) -> list[ApiToken]:
    return list_api_tokens(db)


@post("/api/tokens", status_code=200, guards=[require_owner_auth], raises=[ValidationException])
async def api_tokens_create(
    data: CreateTokenRequest, db: NamedDependency[sqlite3.Connection]
) -> Response[CreatedToken]:
    name = data.name.strip() or "Untitled"
    expiry_hours_raw = data.expiry_hours.strip() if data.expiry_hours else ""
    expires_at: datetime | None
    if not expiry_hours_raw or expiry_hours_raw.lower() == "never":
        expires_at = None
    else:
        try:
            expiry_hours = float(expiry_hours_raw)
        except ValueError:
            expiry_hours = DEFAULT_TOKEN_EXPIRY_HOURS
        if expiry_hours <= 0:
            raise ValidationException(detail="Expiry must be positive")
        expires_at = datetime.now(UTC) + timedelta(hours=expiry_hours)

    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    db.execute(
        "INSERT INTO api_tokens (name, token_hash, expires_at) VALUES (?, ?, ?)",
        (name, token_hash, expires_at.isoformat() if expires_at else ""),
    )
    db.commit()

    return Response(
        content=CreatedToken(
            token=raw_token,
            name=name,
            expires_at=expires_at.isoformat() if expires_at else None,
        ),
        status_code=200,
        media_type=MediaType.JSON,
    )


@delete("/api/tokens/{token_id:int}", guards=[require_owner_auth])
async def api_tokens_delete(token_id: FromPath[int], db: NamedDependency[sqlite3.Connection]) -> None:
    db.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,))
    db.commit()


# ─── Compute Space Logs ────────────────────────────────────────────────────


# The System page polls this every few seconds; serving the whole file (up to
# the 10 MB rotation limit) makes each poll take ~1s on a small VPS.
_LOG_TAIL_BYTES = 256 * 1024


@get(
    "/api/compute_space_logs",
    guards=[require_owner_auth],
    media_type=MediaType.TEXT,
    sync_to_thread=False,
    raises=[ServiceUnavailableException],
)
def compute_space_logs() -> Response[str]:
    """Return the tail (last 256 KiB) of the compute space log file."""
    return Response(content=read_log_tail(), status_code=200, media_type=MediaType.TEXT)


def read_log_tail() -> str:
    log_path = get_log_path()
    if log_path is None:
        raise ServiceUnavailableException(detail="Log file not configured")
    with open(log_path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - _LOG_TAIL_BYTES))
        text = f.read().decode("utf-8", errors="replace")
    if size > _LOG_TAIL_BYTES:
        text = text[text.find("\n") + 1 :]
    return text


# ─── Health & Security ─────────────────────────────────────────────────────


@get(
    "/health",
    sync_to_thread=False,
    responses={503: ResponseSpec(data_container=HealthRestarting, description="The service is restarting.")},
)
def health() -> Response[HealthRestarting] | HealthOk:
    if is_shutdown_pending():
        return Response(content=HealthRestarting(status="restarting"), status_code=503)
    return HealthOk(status="ok")


def listening_ports_response(db: sqlite3.Connection) -> ListeningPortsResponse:
    """TCP ports listening on external-facing or wildcard interfaces, with classification.

    Loopback-only listeners are excluded — they are not reachable from outside the VM.
    """
    all_ports = list_listening_ports(db=db)
    return ListeningPortsResponse(ports=external_ports(all_ports), enumeration_failed=not all_ports)


@get("/api/listening-ports", guards=[require_owner_auth], sync_to_thread=False)
def listening_ports(db: NamedDependency[sqlite3.Connection]) -> ListeningPortsResponse:
    return listening_ports_response(db)


# sync_to_thread: a refresh (or the first request after boot) walks app data
# and queries podman, which takes seconds and would stall the event loop.
@get("/api/storage-status", guards=[require_owner_auth], sync_to_thread=True)
def api_storage_status(config: NamedDependency[Config], refresh: FromQuery[bool] = False) -> UsageSnapshot:
    return refresh_usage_snapshot(config) if refresh else get_usage_snapshot(config)


@post("/api/storage-guard", status_code=200, guards=[require_owner_auth], sync_to_thread=False)
def toggle_storage_guard(data: ToggleStorageGuardRequest) -> StorageGuardResponse:
    """Pause or resume the storage guard."""
    set_guard_paused(data.paused)
    return StorageGuardResponse(guard_paused=is_guard_paused())


# ─── SSH Toggle ────────────────────────────────────────────────────────────


@get("/api/ssh-status", guards=[require_owner_auth], sync_to_thread=False)
def ssh_status() -> SshStatusResponse:
    return SshStatusResponse(ssh_enabled=is_sshd_active())


@post("/toggle-ssh", status_code=200, guards=[require_owner_auth], sync_to_thread=False)
def toggle_ssh() -> SshStatusResponse:
    if is_sshd_active():
        subprocess.run(
            ["sudo", "-n", "systemctl", "stop", "ssh.service", "sshd.service", "ssh.socket"],
            timeout=10,
        )
        subprocess.run(
            ["sudo", "-n", "systemctl", "mask", "ssh.service", "sshd.service", "ssh.socket"],
            timeout=10,
        )
        return SshStatusResponse(ssh_enabled=False)
    subprocess.run(
        ["sudo", "-n", "systemctl", "unmask", "ssh.service", "sshd.service", "ssh.socket"],
        timeout=10,
    )
    subprocess.run(["sudo", "-n", "systemctl", "start", "ssh.service"], timeout=10)
    return SshStatusResponse(ssh_enabled=is_sshd_active())


# ─── Router restart ────────────────────────────────────────────────────────


@post(
    "/api/drop-docker-cache",
    status_code=200,
    guards=[require_owner_auth],
    sync_to_thread=False,
    raises=[InternalServerException],
)
def drop_docker_cache() -> Response[DropCacheOk]:
    """Drop the container build cache to free disk space."""
    try:
        output = drop_docker_build_cache()
    except RuntimeError as e:
        raise InternalServerException(detail="Failed to drop build cache", extra={"output": str(e)}) from e
    return Response(content=DropCacheOk(ok=True, output=output), status_code=200, media_type=MediaType.JSON)


@get("/api/version", guards=[require_owner_auth])
async def api_version() -> VersionInfo:
    return await version_info()


async def version_info() -> VersionInfo:
    """Return git branch/SHA of the running Cloud in a Bottle checkout.

    If Cloud in a Bottle wasn't installed via git, sha/short_sha are empty and dirty is False.
    """
    try:
        sha = await get_head_sha(OPENHOST_PROJECT_DIR)
        branch = await get_branch_name(OPENHOST_PROJECT_DIR)
        dirty = await is_dirty(OPENHOST_PROJECT_DIR)
    except Exception:
        return VersionInfo(branch=None, sha="", short_sha="", dirty=False)
    return VersionInfo(branch=branch, sha=sha, short_sha=sha[:8], dirty=dirty)


# ─── Diagnostics ─────────────────────────────────────────────────────────


@get("/api/resource-usage", guards=[require_owner_auth])
async def api_resource_usage(db: NamedDependency[sqlite3.Connection]) -> ResourceUsage:
    return await collect_resource_usage(db)


def _diagnostics_filename(zone_domain: str) -> str:
    """Build a safe, timestamped filename for a downloaded diagnostics bundle."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    # zone_domain may contain a ':<port>' and dots; keep only filename-safe chars.
    safe_zone = "".join(c if c.isalnum() or c in "-." else "_" for c in zone_domain) or "openhost"
    return f"openhost-diagnostics-{safe_zone}-{stamp}.json"


@get("/api/diagnostics", guards=[require_owner_auth])
async def api_diagnostics(
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
    download: FromQuery[bool] = False,
) -> Response[PlatformDiagnostics]:
    """Return a full instance diagnostics bundle for debugging.

    Includes the Cloud in a Bottle git checkout, host OS/Python/dependency versions,
    container runtime info, disk usage, and a summary of every installed app.

    ``?download=1`` adds a Content-Disposition header so browsers save the JSON
    to a timestamped file instead of rendering it inline.
    """
    diagnostics = await collect_platform_diagnostics(db, config)
    headers = None
    if download:
        headers = {"Content-Disposition": f'attachment; filename="{_diagnostics_filename(diagnostics.zone_domain)}"'}
    return Response(content=diagnostics, status_code=200, media_type=MediaType.JSON, headers=headers)


@post("/restart_router", status_code=200, guards=[require_owner_auth])
async def restart_router() -> Response[OkResponse]:
    """Restart the router systemd service to pick up code changes."""
    try:
        await asyncio.to_thread(system_agent_reset_restart_limit_sync)
    except SystemAgentError as exc:
        raise ServiceUnavailableException(detail="could not prepare the instance for a safe restart") from exc
    return Response(content=OkResponse(ok=True), background=BackgroundTask(_restart_after_response))


async def _restart_after_response() -> None:
    await asyncio.sleep(0.05)
    trigger_restart()


system_routes = Router(
    path="/",
    route_handlers=[
        api_tokens_list,
        api_tokens_create,
        api_tokens_delete,
        compute_space_logs,
        health,
        listening_ports,
        api_storage_status,
        toggle_storage_guard,
        ssh_status,
        toggle_ssh,
        drop_docker_cache,
        api_version,
        api_resource_usage,
        api_diagnostics,
        restart_router,
    ],
)
