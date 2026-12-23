"""The platform service: running the instance, for apps and tokens the owner has allowed to."""

import asyncio
import json
import os
import sqlite3
from collections.abc import Callable
from typing import Any

import attr
from litestar import Litestar
from litestar import MediaType
from litestar import Request
from litestar import Response
from litestar import get
from litestar import post
from litestar.di import NamedDependency
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.exceptions import NotAuthorizedException
from litestar.exceptions import NotFoundException
from litestar.exceptions import PermissionDeniedException
from litestar.exceptions import ValidationException
from litestar.exceptions.responses import create_exception_response
from litestar.params import FromPath
from litestar.response import Redirect

from compute_space.config import Config
from compute_space.config import provide_config
from compute_space.core.apps import validate_manifest
from compute_space.core.archive_backend import effective_archive_dir
from compute_space.core.auth.permissions_v2 import Grant
from compute_space.core.auth.permissions_v2 import GrantedPermission
from compute_space.core.auth.permissions_v2 import WireGrant
from compute_space.core.auth.permissions_v2 import get_granted_permissions_v2
from compute_space.core.auth.permissions_v2 import insert_permission
from compute_space.core.auth.platform_grants import ALL_APPS
from compute_space.core.auth.platform_grants import READ_SYSTEM_GRANT
from compute_space.core.auth.platform_grants import PlatformAccess
from compute_space.core.auth.platform_grants import deploy_grant
from compute_space.core.auth.platform_grants import is_deployable_repo_url
from compute_space.core.auth.platform_grants import manage_apps_grant
from compute_space.core.auth.platform_grants import read_apps_grant
from compute_space.core.containers import get_docker_logs
from compute_space.core.logging import logger
from compute_space.core.manifest import AppManifest
from compute_space.core.service_interface.headers import CONSUMER_ID_HEADER
from compute_space.core.service_interface.headers import PERMISSIONS_HEADER
from compute_space.core.storage import UsageSnapshot
from compute_space.core.storage import get_usage_snapshot
from compute_space.db import provide_db
from compute_space.web.exceptions import ConflictException
from compute_space.web.routes.api.apps import AddAppRequest
from compute_space.web.routes.api.apps import OkResponse
from compute_space.web.routes.api.apps import UpdateReviewRequiredResponse
from compute_space.web.routes.api.apps import install_app
from compute_space.web.routes.api.apps import reload_app_by_id
from compute_space.web.routes.api.apps import remove_app_by_id
from compute_space.web.routes.api.apps import stop_app_by_id
from compute_space.web.routes.api.system import ListeningPortsResponse
from compute_space.web.routes.api.system import VersionInfo
from compute_space.web.routes.api.system import listening_ports_response
from compute_space.web.routes.api.system import read_log_tail
from compute_space.web.routes.api.system import version_info


class _GrantRequired(Exception):
    def __init__(self, grant: Grant) -> None:
        super().__init__("permission required")
        self.grant = grant


@attr.s(auto_attribs=True, frozen=True)
class PlatformApp:
    app_id: str
    name: str
    version: str
    status: str
    error: str | None
    # Whether the caller deployed it.
    own: bool


@attr.s(auto_attribs=True, frozen=True)
class PlatformApps:
    apps: list[PlatformApp]


@attr.s(auto_attribs=True, frozen=True)
class ReloadRequest:
    update: bool = False


@attr.s(auto_attribs=True, frozen=True)
class RemoveRequest:
    # Required, so an app's data is never deleted by leaving it out.
    keep_data: bool


@attr.s(auto_attribs=True, frozen=True)
class GrantToPassOn:
    service_url: str
    grant: WireGrant


@attr.s(auto_attribs=True, frozen=True)
class DeployRequest:
    repo_url: str
    app_name: str | None = None
    grants: list[GrantToPassOn] = attr.Factory(list)


@attr.s(auto_attribs=True, frozen=True)
class DeployResponse:
    app_id: str
    name: str
    status: str


@attr.s(auto_attribs=True, frozen=True)
class SystemInfo:
    version: VersionInfo
    storage: UsageSnapshot
    listening_ports: ListeningPortsResponse


def _provide_access(request: Request[Any, Any, Any]) -> PlatformAccess:
    """Trusts the caller headers: this app is only reachable in-process, from the proxy that sets them."""
    permissions = json.loads(request.headers[PERMISSIONS_HEADER])
    return PlatformAccess(
        caller_id=request.headers[CONSUMER_ID_HEADER],
        grants=[p["grant"] for p in permissions if p["scope"] == "global"],
    )


def _load_app(
    app_id: str,
    access: PlatformAccess,
    allowed: Callable[[str, str | None], bool],
    needed: Grant,
    db: sqlite3.Connection,
) -> sqlite3.Row:
    """The app's row, if the caller may use it.

    A missing app looks the same as one out of reach, unless the caller can see every app anyway."""
    row: sqlite3.Row | None = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    if row is None and access.can_read_every_app():
        raise NotFoundException(detail="App not found")
    if row is None or not allowed(app_id, row["deployed_by"]):
        raise _GrantRequired(needed)
    return row


def _readable_app(app_id: str, access: PlatformAccess, db: sqlite3.Connection) -> sqlite3.Row:
    return _load_app(app_id, access, access.can_read_app, read_apps_grant(app_id), db)


def _manageable_app(app_id: str, access: PlatformAccess, db: sqlite3.Connection) -> sqlite3.Row:
    return _load_app(app_id, access, access.can_manage_app, manage_apps_grant(app_id), db)


def _platform_app(row: sqlite3.Row, access: PlatformAccess) -> PlatformApp:
    return PlatformApp(
        app_id=row["app_id"],
        name=row["name"],
        version=row["version"],
        status=row["status"],
        error=row["error_message"],
        own=row["deployed_by"] == access.caller_id,
    )


@get("/apps")
async def list_apps(access: NamedDependency[PlatformAccess], db: NamedDependency[sqlite3.Connection]) -> PlatformApps:
    """The apps the caller can see."""
    if not access.can_read_any_app():
        raise _GrantRequired(read_apps_grant(ALL_APPS))
    rows = db.execute("SELECT * FROM apps ORDER BY name").fetchall()
    return PlatformApps(
        apps=[_platform_app(r, access) for r in rows if access.can_read_app(r["app_id"], r["deployed_by"])]
    )


@get("/apps/{app_id:str}")
async def get_app(
    app_id: FromPath[str], access: NamedDependency[PlatformAccess], db: NamedDependency[sqlite3.Connection]
) -> PlatformApp:
    return _platform_app(_readable_app(app_id, access, db), access)


@get("/apps/{app_id:str}/logs", media_type=MediaType.TEXT)
async def app_logs(
    app_id: FromPath[str],
    access: NamedDependency[PlatformAccess],
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
) -> str:
    row = _readable_app(app_id, access, db)
    return get_docker_logs(row["name"], config.temporary_data_dir, row["container_id"])


@post("/apps/{app_id:str}/stop", status_code=200)
async def stop_app(
    app_id: FromPath[str], access: NamedDependency[PlatformAccess], db: NamedDependency[sqlite3.Connection]
) -> OkResponse:
    _manageable_app(app_id, access, db)
    return stop_app_by_id(app_id, db)


@post("/apps/{app_id:str}/reload", status_code=200)
async def reload_app(
    request: Request[Any, Any, Any],
    app_id: FromPath[str],
    data: ReloadRequest,
    access: NamedDependency[PlatformAccess],
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
) -> OkResponse:
    """Restart an app, or start a stopped one, optionally updating it first.

    An update that changes the app's settings or permissions is refused: only the owner can approve one."""
    _manageable_app(app_id, access, db)
    result = await reload_app_by_id(
        app_id,
        update=data.update,
        continue_oauth=False,
        approve_new_permissions=False,
        db=db,
        config=config,
        request=request,
    )
    if isinstance(result, Redirect):
        raise ConflictException(detail="The owner needs to connect GitHub before this app can be updated")
    if isinstance(result.content, UpdateReviewRequiredResponse):
        raise ConflictException(
            detail="The owner needs to approve this update", extra={"code": "update_review_required"}
        )
    return OkResponse(ok=True)


@post("/apps/{app_id:str}/remove", status_code=202)
async def remove_app(
    app_id: FromPath[str],
    data: RemoveRequest,
    access: NamedDependency[PlatformAccess],
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
) -> OkResponse:
    _manageable_app(app_id, access, db)
    remove_app_by_id(app_id, data.keep_data, db, config)
    return OkResponse(ok=True)


def _refuse_elevated_manifest(manifest: AppManifest) -> None:
    """Only the owner may install an app that can get outside the sandbox."""
    elevated = {
        "Linux capabilities": manifest.capabilities,
        "host devices": manifest.devices,
        "host networking": manifest.network_host,
        "access to all app data": manifest.access_all_app_data,
    }
    asked = [name for name, value in elevated.items() if value]
    if asked:
        raise PermissionDeniedException(
            detail=f"Only the owner can install this app, because it asks for: {', '.join(asked)}",
            extra={"code": "elevated_app"},
        )


def _refuse_existing_data(app_name: str, config: Config, db: sqlite3.Connection) -> None:
    """An app gets the data kept under its name, which may be from an app the caller has nothing to do with."""
    parents = [
        os.path.join(config.persistent_data_dir, "app_data"),
        os.path.join(config.temporary_data_dir, "app_temp_data"),
        effective_archive_dir(config, db),
    ]
    if any(os.path.lexists(os.path.join(parent, app_name)) for parent in parents):
        raise ConflictException(detail=f"There is already data for an app named '{app_name}'; choose another name")


def _held_copies(caller_id: str, wanted: GrantToPassOn) -> list[GrantedPermission]:
    """The caller's own copies of a grant, whose scope is as far as it can be passed on."""
    key = json.dumps(wanted.grant, sort_keys=True)
    held = [
        g
        for g in get_granted_permissions_v2(caller_id, wanted.service_url)
        if json.dumps(g.grant, sort_keys=True) == key
    ]
    if not held:
        raise PermissionDeniedException(
            detail=f"You can only pass on permissions you have, and don't have {key} for '{wanted.service_url}'",
            extra={"code": "grant_not_held"},
        )
    return held


@post("/apps", status_code=200)
async def deploy_app(
    data: DeployRequest,
    access: NamedDependency[PlatformAccess],
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
) -> DeployResponse:
    """Install an app, giving it only the listed grants, each of which the caller must hold itself."""
    repo_url = data.repo_url.strip()
    if not is_deployable_repo_url(repo_url):
        raise ValidationException(detail="repo_url must be a plain https:// repository URL, optionally with an @ref")
    if not access.can_deploy(repo_url):
        raise _GrantRequired(deploy_grant(repo_url.partition("@")[0]))
    passed_on = [(g.service_url, held) for g in data.grants for held in _held_copies(access.caller_id, g)]

    def check_manifest(manifest: AppManifest) -> None:
        _refuse_elevated_manifest(manifest)
        app_name = app_name_override or manifest.name
        if error := validate_manifest(manifest, db, app_name=app_name):
            raise ValidationException(detail=error)
        _refuse_existing_data(app_name, config, db)

    app_name_override = (data.app_name or "").strip() or None
    try:
        installed = await install_app(
            AddAppRequest(repo_url=repo_url, app_name=app_name_override), config, check_manifest=check_manifest
        )
    except NotAuthorizedException as e:
        raise ConflictException(detail="The owner needs to connect GitHub before this app can be installed") from e

    db.execute("UPDATE apps SET deployed_by = ? WHERE app_id = ?", (access.caller_id, installed.app_id))
    for service_url, held in passed_on:
        insert_permission(db, installed.app_id, service_url, held.grant, held.scope, held.provider_app_id)
    db.commit()
    return DeployResponse(app_id=installed.app_id, name=installed.app_name, status=installed.status)


def _require_read_system(access: PlatformAccess) -> None:
    if not access.can_read_system():
        raise _GrantRequired(READ_SYSTEM_GRANT)


@get("/system")
async def system_info(
    access: NamedDependency[PlatformAccess],
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
) -> SystemInfo:
    _require_read_system(access)
    return SystemInfo(
        version=await version_info(),
        storage=await asyncio.to_thread(get_usage_snapshot, config),
        listening_ports=await asyncio.to_thread(listening_ports_response, db),
    )


@get("/system/logs", media_type=MediaType.TEXT)
async def system_logs(access: NamedDependency[PlatformAccess]) -> str:
    """The end of the router's own log."""
    _require_read_system(access)
    return read_log_tail()


def _grant_required_response(_request: Request[Any, Any, Any], exc: _GrantRequired) -> Response[dict[str, Any]]:
    content = {"error": "permission_required", "required_grant": {"grant": exc.grant, "scope": "global"}}
    return Response(content=content, status_code=403)


def _error_response(request: Request[Any, Any, Any], exc: Exception) -> Response[Any]:
    if not isinstance(exc, HTTPException) or exc.status_code >= 500:
        logger.opt(exception=exc).error("Platform service call failed: {} {}", request.method, request.url.path)
    return create_exception_response(request=request, exc=exc)


platform_service_app = Litestar(
    route_handlers=[
        list_apps,
        get_app,
        app_logs,
        stop_app,
        reload_app,
        remove_app,
        deploy_app,
        system_info,
        system_logs,
    ],
    dependencies={
        "access": Provide(_provide_access, sync_to_thread=False),
        "db": Provide(provide_db),
        "config": Provide(provide_config, sync_to_thread=False),
    },
    exception_handlers={_GrantRequired: _grant_required_response, Exception: _error_response},
    openapi_config=None,
)
