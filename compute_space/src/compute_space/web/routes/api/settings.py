from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
from datetime import time
from enum import StrEnum
from time import monotonic
from typing import Annotated
from typing import Any

import attr
import bcrypt
from litestar import Request
from litestar import Response
from litestar import Router
from litestar import get
from litestar import post
from litestar.background_tasks import BackgroundTask
from litestar.di import NamedDependency
from litestar.exceptions import InternalServerException
from litestar.exceptions import NotFoundException
from litestar.exceptions import PermissionDeniedException
from litestar.exceptions import ServiceUnavailableException
from litestar.exceptions import ValidationException
from litestar.params import FromQuery
from litestar.params import QueryParameter
from litestar.response import Redirect

from compute_space.config import Config
from compute_space.core.auth.auth import create_session
from compute_space.core.auth.auth import read_owner_username
from compute_space.core.auth.auth import update_owner_username
from compute_space.core.auth.auth import validate_owner_username
from compute_space.core.auto_update.app_config import read_app_auto_update_enabled
from compute_space.core.auto_update.app_config import read_app_last_run
from compute_space.core.auto_update.app_config import write_app_auto_update_enabled
from compute_space.core.auto_update.config import AutoUpdateConfig
from compute_space.core.auto_update.config import is_valid_timezone
from compute_space.core.auto_update.config import read_auto_update_config
from compute_space.core.auto_update.config import read_last_run
from compute_space.core.auto_update.config import write_auto_update_config
from compute_space.core.auto_update.runner import reschedule_app_auto_update
from compute_space.core.auto_update.runner import reschedule_auto_update
from compute_space.core.connect import build_connect_url
from compute_space.core.connect import exchange_code_for_credential
from compute_space.core.domains import primary_domain
from compute_space.core.identity_store import get_connect_base_url
from compute_space.core.identity_store import get_instance_identity
from compute_space.core.identity_store import set_instance_identity
from compute_space.core.system_agent.client import SystemAgentError
from compute_space.core.system_agent.client import apply_lock
from compute_space.core.system_agent.client import system_agent_apply
from compute_space.core.system_agent.client import system_agent_fetch
from compute_space.core.system_agent.client import system_agent_get_remote
from compute_space.core.system_agent.client import system_agent_reset_restart_limit_sync
from compute_space.core.system_agent.client import system_agent_set_prereleases
from compute_space.core.system_agent.client import system_agent_set_remote
from compute_space.core.system_agent.client import system_agent_status
from compute_space.core.system_agent.progress import read_progress
from compute_space.core.system_agent.update_token import new_update_token
from compute_space.core.system_agent.update_token import persist_update_token
from compute_space.core.updates import trigger_restart
from compute_space.core.util import not_blank
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.auth.auth import require_owner_auth_allowing_cross_site_navigation
from compute_space.web.auth.cookies import build_session_cookie
from compute_space.web.exceptions import BadGatewayException
from compute_space.web.exceptions import ConflictException
from compute_space.web.helpers.zone import zone_for_request
from openhost_system_agent.protocol import RemoteInfo

# --- request / response types -----------------------------------------------


class UpdateState(StrEnum):
    UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
    UP_TO_DATE = "UP_TO_DATE"
    ERROR = "ERROR"
    OS_UPGRADING = "OS_UPGRADING"


_GIT_STATE_TO_UPDATE_STATE = {
    "UP_TO_DATE": UpdateState.UP_TO_DATE,
    "BEHIND_REMOTE": UpdateState.UPDATE_AVAILABLE,
    "DIRTY": UpdateState.UPDATE_AVAILABLE,
}

# Explanatory text shown to the owner for git states that need a heads-up
# beyond the generic "Updates available." message.
_GIT_STATE_NOTICE: dict[str, str] = {
    # The apply refuses to run on a dirty tree, so say so instead of letting the
    # owner click into a guaranteed failure.
    "DIRTY": (
        "This instance has uncommitted local changes. Updating will refuse to run until they are "
        "committed or discarded."
    ),
}


_OS_UPGRADE_RUNNING_NOTICE = (
    "This instance is upgrading Ubuntu in the background. It will restart on its own, then finish updating."
)


@attr.s(auto_attribs=True, frozen=True)
class SetRemoteRequest:
    url: str = attr.ib(validator=not_blank)


@attr.s(auto_attribs=True, frozen=True)
class SetPrereleasesRequest:
    enabled: bool


@attr.s(auto_attribs=True, frozen=True)
class SetOwnerUsernameRequest:
    username: str = attr.ib(validator=not_blank)


@attr.s(auto_attribs=True, frozen=True)
class CheckUpdatesResponse:
    state: str
    error: str | None = None


@attr.s(auto_attribs=True, frozen=True)
class ApplyUpdateResponse:
    # Carried by the browser to the detached updater so it authenticates the
    # owner's tab and streams live progress during the downtime.
    token: str


@attr.s(auto_attribs=True, frozen=True)
class OwnerUsernameResponse:
    username: str | None


# --- routes -----------------------------------------------------------------


@get("/api/settings/get-remote", guards=[require_owner_auth], raises=[InternalServerException])
async def get_remote() -> RemoteInfo:
    try:
        return await system_agent_get_remote()
    except SystemAgentError as e:
        raise InternalServerException(detail="Failed to read the git remote", extra={"output": str(e)}) from e


@post("/api/settings/set-remote", status_code=200, guards=[require_owner_auth], raises=[InternalServerException])
async def set_remote(data: SetRemoteRequest) -> RemoteInfo:
    try:
        return await system_agent_set_remote(data.url.strip())
    except SystemAgentError as e:
        raise InternalServerException(detail="Failed to set the git remote", extra={"output": str(e)}) from e


@post("/api/settings/set-prereleases", status_code=200, guards=[require_owner_auth], raises=[InternalServerException])
async def set_prereleases(data: SetPrereleasesRequest) -> RemoteInfo:
    try:
        return await system_agent_set_prereleases(data.enabled)
    except SystemAgentError as e:
        raise InternalServerException(
            detail="Failed to save the release candidate setting", extra={"output": str(e)}
        ) from e


@get("/api/settings/update", guards=[require_owner_auth])
async def check_for_updates() -> CheckUpdatesResponse:
    try:
        fetch_result = await system_agent_fetch()
    except SystemAgentError as e:
        return CheckUpdatesResponse(state=UpdateState.ERROR, error=str(e))

    try:
        migration_status = await system_agent_status()
    except SystemAgentError as e:
        return CheckUpdatesResponse(state=UpdateState.ERROR, error=str(e))

    if migration_status.os_upgrade_running:
        return CheckUpdatesResponse(state=UpdateState.OS_UPGRADING, error=_OS_UPGRADE_RUNNING_NOTICE)

    if not migration_status.ok and migration_status.reason == "behind":
        # A "behind" host just needs pending system migrations applied, which the
        # Update button does (it runs the same `openhost_system_agent update apply`
        # the CLI status message suggests). Surfacing that CLI-oriented message here
        # would wrongly tell the owner to SSH in, so we treat this like any other
        # available update and let the button handle it.
        notice = None
        if migration_status.os_upgrade_error is not None:
            notice = f"The last Ubuntu upgrade failed. Updating tries again. {migration_status.os_upgrade_error}"
        return CheckUpdatesResponse(state=UpdateState.UPDATE_AVAILABLE, error=notice)

    if not migration_status.ok:
        return CheckUpdatesResponse(state=UpdateState.ERROR, error=migration_status.message)

    state = _GIT_STATE_TO_UPDATE_STATE.get(fetch_result.state)
    if state is None:
        return CheckUpdatesResponse(state=UpdateState.ERROR, error=f"Unknown git state: {fetch_result.state}")

    return CheckUpdatesResponse(state=state, error=_GIT_STATE_NOTICE.get(fetch_result.state))


@post(
    "/api/settings/update",
    status_code=200,
    guards=[require_owner_auth],
    raises=[ConflictException, InternalServerException],
)
async def apply_update() -> Response[ApplyUpdateResponse]:
    if apply_lock.locked():
        raise ConflictException(detail="An update is already in progress.", extra={"code": "update_in_progress"})
    await apply_lock.acquire()

    # Any error before the apply task is scheduled must release the lock.
    handed_off = False
    try:
        try:
            migration_status = await system_agent_status()
        except SystemAgentError as e:
            raise InternalServerException(detail="Failed to read migration status", extra={"output": str(e)}) from e

        if migration_status.os_upgrade_running:
            raise ConflictException(detail=_OS_UPGRADE_RUNNING_NOTICE, extra={"code": "update_in_progress"})

        if not migration_status.ok and migration_status.reason != "behind":
            raise ConflictException(detail=migration_status.message, extra={"code": "migrations_not_ok"})

        token = new_update_token()
        await persist_update_token(token)

        # A response background task, not create_task: the apply stops openhost
        # moments after launch, so the browser must already hold this response.
        response = Response(content=ApplyUpdateResponse(token=token), status_code=200)
        response.background = BackgroundTask(system_agent_apply)
        handed_off = True
        return response
    finally:
        if not handed_off and apply_lock.locked():
            apply_lock.release()


@attr.s(auto_attribs=True, frozen=True)
class AutoUpdateRequest:
    enabled: bool
    # "HH:MM" on the clock in `timezone`.
    time: str
    # An IANA name, e.g. "America/Chicago".
    timezone: str


@attr.s(auto_attribs=True, frozen=True)
class AutoUpdateResponse:
    enabled: bool
    time: str
    timezone: str
    last_run_at: str | None
    last_run_message: str | None


def auto_update_response(db: sqlite3.Connection) -> AutoUpdateResponse:
    config = read_auto_update_config(db)
    last_run = read_last_run(db)
    return AutoUpdateResponse(
        enabled=config.enabled,
        time=config.time.strftime("%H:%M"),
        timezone=config.timezone,
        last_run_at=last_run.at.isoformat() if last_run else None,
        last_run_message=last_run.describe() if last_run else None,
    )


@get("/api/settings/auto-update", guards=[require_owner_auth])
async def get_auto_update(db: NamedDependency[sqlite3.Connection]) -> AutoUpdateResponse:
    return auto_update_response(db)


@post("/api/settings/auto-update", status_code=200, guards=[require_owner_auth], raises=[ValidationException])
async def set_auto_update(data: AutoUpdateRequest, db: NamedDependency[sqlite3.Connection]) -> AutoUpdateResponse:
    if not re.fullmatch(r"\d{2}:\d{2}", data.time):
        raise ValidationException(detail="Time must be HH:MM", extra={"code": "invalid_time"})
    try:
        update_time = time.fromisoformat(data.time)
    except ValueError as e:
        raise ValidationException(detail="Time must be HH:MM", extra={"code": "invalid_time"}) from e
    if not is_valid_timezone(data.timezone):
        raise ValidationException(detail=f"Unknown timezone: {data.timezone}", extra={"code": "invalid_timezone"})
    previous = read_auto_update_config(db)
    config = AutoUpdateConfig(enabled=data.enabled, time=update_time, timezone=data.timezone)
    write_auto_update_config(db, config)
    reschedule_auto_update(config)
    # App updates share the time, so a new one moves them too. Turning instance updates on or off shouldn't postpone
    # a pending catch-up of missed app updates.
    if config.time != previous.time or config.timezone != previous.timezone:
        reschedule_app_auto_update(config)
    return auto_update_response(db)


@attr.s(auto_attribs=True, frozen=True)
class AppAutoUpdateRequest:
    enabled: bool


@attr.s(auto_attribs=True, frozen=True)
class AppAutoUpdateResultResponse:
    app_name: str
    # updated, up_to_date, needs_approval, skipped or failed.
    outcome: str
    detail: str | None


@attr.s(auto_attribs=True, frozen=True)
class AppAutoUpdateResponse:
    enabled: bool
    last_run_at: str | None
    # Every installed app's outcome in the last scheduled run; empty before the first.
    last_run_results: list[AppAutoUpdateResultResponse]


def app_auto_update_response(db: sqlite3.Connection) -> AppAutoUpdateResponse:
    last_run = read_app_last_run(db)
    return AppAutoUpdateResponse(
        enabled=read_app_auto_update_enabled(db),
        last_run_at=last_run.at.isoformat() if last_run else None,
        last_run_results=[
            AppAutoUpdateResultResponse(app_name=r.app_name, outcome=r.outcome, detail=r.detail)
            for r in (last_run.results if last_run else [])
        ],
    )


@get("/api/settings/app-auto-update", guards=[require_owner_auth])
async def get_app_auto_update(db: NamedDependency[sqlite3.Connection]) -> AppAutoUpdateResponse:
    return app_auto_update_response(db)


@post("/api/settings/app-auto-update", status_code=200, guards=[require_owner_auth])
async def set_app_auto_update(
    data: AppAutoUpdateRequest, db: NamedDependency[sqlite3.Connection]
) -> AppAutoUpdateResponse:
    was_enabled = read_app_auto_update_enabled(db)
    write_app_auto_update_enabled(db, data.enabled)
    # So turning this on after the day's time has passed waits for tomorrow, rather than counting as a missed run. Only
    # then: saving it again shouldn't postpone a pending catch-up of missed app updates.
    if data.enabled and not was_enabled:
        reschedule_app_auto_update(read_auto_update_config(db))
    return app_auto_update_response(db)


@attr.s(auto_attribs=True, frozen=True)
class UpdateProgressResponse:
    entries: list[dict[str, Any]]
    terminal: bool


@get("/updates", guards=[require_owner_auth])
async def update_progress() -> UpdateProgressResponse:
    # Same path and shape the detached updater serves while openhost is stopped, so
    # the page polls one endpoint throughout. This one answers at the ends of the
    # update -- before the stop, and once we are back -- and it is what the page
    # sees the terminal "done" on, which is what sends it to the dashboard. It
    # returns the whole log, so the finished update stays readable afterwards.
    view = read_progress()
    return UpdateProgressResponse(entries=view.entries, terminal=view.terminal)


@post("/api/settings/restart_compute_space", status_code=204, guards=[require_owner_auth])
async def restart_compute_space() -> None:
    try:
        await asyncio.to_thread(system_agent_reset_restart_limit_sync)
    except SystemAgentError as exc:
        raise ServiceUnavailableException(detail="could not prepare the instance for a safe restart") from exc
    trigger_restart()


# --- Connect to Imbue -------------------------------------------------------


@attr.s(auto_attribs=True, frozen=True)
class ConnectStatusResponse:
    # Whether the "Connect to Imbue" button should be shown (an Imbue URL is
    # configured) and whether this instance already holds a credential.
    available: bool
    connected: bool


@attr.s(auto_attribs=True, frozen=True)
class ConnectStartResponse:
    # The Imbue authorization URL the browser should be sent to.
    redirect_url: str


@get("/api/settings/connect-imbue/status", guards=[require_owner_auth])
async def connect_imbue_status(
    config: NamedDependency[Config], db: NamedDependency[sqlite3.Connection]
) -> ConnectStatusResponse:
    return ConnectStatusResponse(
        available=bool(get_connect_base_url(db)),
        connected=get_instance_identity(db, config) is not None,
    )


# `state` -> monotonic expiry for connects started from Settings, so the callback only accepts a code from a flow
# this instance started. In memory because the router is a single process; a restart just fails an in-flight connect.
_pending_connect_states: dict[str, float] = {}
_CONNECT_STATE_TTL_SECONDS = 600


@post(
    "/api/settings/connect-imbue/start",
    status_code=200,
    guards=[require_owner_auth],
    raises=[ServiceUnavailableException],
)
async def connect_imbue_start(
    config: NamedDependency[Config],
    db: NamedDependency[sqlite3.Connection],
    request: Request[Any, Any, Any],
) -> ConnectStartResponse:
    frontend = get_connect_base_url(db)
    if not frontend:
        raise ServiceUnavailableException(
            detail="Connect to Imbue is not available on this deployment", extra={"code": "connect_unavailable"}
        )
    # The one-time code is returned to this instance's own https origin, so derive
    # it from the request (honoring proxy headers).
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    zone = primary_domain(db).name
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or zone
    instance_base = f"{scheme}://{host}"
    now = monotonic()
    for expired in [k for k, exp in list(_pending_connect_states.items()) if exp <= now]:
        _pending_connect_states.pop(expired, None)
    state = secrets.token_urlsafe(32)
    _pending_connect_states[state] = now + _CONNECT_STATE_TTL_SECONDS
    return ConnectStartResponse(redirect_url=build_connect_url(frontend, zone, instance_base, state))


@get(
    "/api/settings/connect-imbue/callback",
    # Imbue redirects the owner here from its own site; `state` is what makes accepting that safe.
    guards=[require_owner_auth_allowing_cross_site_navigation],
    sync_to_thread=True,
    raises=[ServiceUnavailableException, BadGatewayException],
)
def connect_imbue_callback(
    config: NamedDependency[Config],
    db: NamedDependency[sqlite3.Connection],
    code: FromQuery[str] = "",
    # "state" is a reserved handler kwarg in Litestar, so the query parameter needs another name here.
    connect_state: Annotated[str, QueryParameter(name="state")] = "",
) -> Redirect:
    """Exchange the one-time code and store the credential.

    Imbue returns the one-time code here (?code=), along with the ``state`` that
    ``connect_imbue_start`` put in the callback URL. A missing, unknown or expired
    ``state`` is refused without exchanging the code. Otherwise we exchange it for
    the credential and write it into the DB settings table, which is read live by
    the services that use it — so no restart is needed. Redirects back to Settings.

    Sync + sync_to_thread so the blocking exchange (httpx) doesn't stall the event
    loop for other (proxied app) traffic.
    """
    frontend = get_connect_base_url(db)
    if not frontend:
        raise ServiceUnavailableException(
            detail="Connect to Imbue is not available on this deployment", extra={"code": "connect_unavailable"}
        )
    expires = _pending_connect_states.pop(connect_state, None)
    if expires is None or expires <= monotonic() or not code.strip():
        return Redirect(path="/settings?connect=error")
    try:
        credential = exchange_code_for_credential(frontend, code.strip())
        set_instance_identity(db, credential)
    except RuntimeError as e:
        raise BadGatewayException(detail=str(e), extra={"code": "connect_exchange_failed"}) from e
    return Redirect(path="/settings?connect=ok")


@attr.s(auto_attribs=True, frozen=True)
class ChangePasswordRequest:
    current_password: str
    new_password: str
    confirm_password: str


@attr.s(auto_attribs=True, frozen=True)
class ChangePasswordResponse:
    ok: bool


@post(
    "/api/settings/change_password",
    status_code=200,
    guards=[require_owner_auth],
    raises=[ValidationException, NotFoundException, PermissionDeniedException],
)
async def change_password(
    data: ChangePasswordRequest, db: NamedDependency[sqlite3.Connection], request: Request[Any, Any, Any]
) -> Response[ChangePasswordResponse]:
    current = data.current_password.strip()
    new_pw = data.new_password.strip()
    confirm = data.confirm_password.strip()

    if not current or not new_pw:
        raise ValidationException(detail="All fields required", extra={"code": "missing_fields"})
    if new_pw != confirm:
        raise ValidationException(detail="Passwords do not match", extra={"code": "password_mismatch"})
    if len(new_pw) < 8:
        raise ValidationException(
            detail="Password must be at least 8 characters", extra={"code": "password_too_short"}
        )

    row = db.execute("SELECT user_id, password_hash FROM users LIMIT 1").fetchone()
    if not row:
        raise NotFoundException(detail="No owner found", extra={"code": "owner_not_found"})

    if not bcrypt.checkpw(current.encode(), row["password_hash"].encode()):
        raise PermissionDeniedException(detail="Current password is incorrect", extra={"code": "wrong_password"})

    new_hash = bcrypt.hashpw(new_pw.encode(), bcrypt.gensalt()).decode()
    db.execute(
        "UPDATE users SET password_hash = ? WHERE user_id = ?",
        (new_hash, row["user_id"]),
    )
    db.execute("DELETE FROM sessions WHERE user_id = ?", (row["user_id"],))
    session_token = create_session(row["user_id"], db)
    db.commit()

    response = Response(ChangePasswordResponse(ok=True))
    response.set_cookie(build_session_cookie(session_token, zone_for_request(request)))
    return response


@get("/api/settings/owner_username", guards=[require_owner_auth])
async def get_owner_username(db: NamedDependency[sqlite3.Connection]) -> OwnerUsernameResponse:
    return OwnerUsernameResponse(username=read_owner_username(db))


@post(
    "/api/settings/owner_username",
    status_code=200,
    guards=[require_owner_auth],
    raises=[ValidationException, InternalServerException],
)
async def set_owner_username(
    data: SetOwnerUsernameRequest, db: NamedDependency[sqlite3.Connection]
) -> OwnerUsernameResponse:
    error = validate_owner_username(data.username)
    if error is not None:
        raise ValidationException(detail=error, extra={"code": "invalid_username"})

    try:
        update_owner_username(db, data.username)
        db.commit()
    except ValueError as e:
        raise ValidationException(detail=str(e), extra={"code": "invalid_username"}) from e
    except sqlite3.Error as e:
        raise InternalServerException(detail="Failed to save the username", extra={"output": str(e)}) from e

    return OwnerUsernameResponse(username=data.username)


api_settings_routes = Router(
    path="/",
    route_handlers=[
        get_remote,
        set_remote,
        set_prereleases,
        check_for_updates,
        apply_update,
        update_progress,
        get_auto_update,
        set_auto_update,
        get_app_auto_update,
        set_app_auto_update,
        restart_compute_space,
        connect_imbue_status,
        connect_imbue_start,
        connect_imbue_callback,
        change_password,
        get_owner_username,
        set_owner_username,
    ],
)
