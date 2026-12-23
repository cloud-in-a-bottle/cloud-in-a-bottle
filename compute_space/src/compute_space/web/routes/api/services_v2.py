import sqlite3
from typing import Any

import attr
from litestar import Request
from litestar import Router
from litestar import delete
from litestar import get
from litestar import post
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.params import FromQuery

from compute_space.core.auth.permissions_v2 import WireGrant
from compute_space.core.auth.permissions_v2 import get_all_permissions_v2
from compute_space.core.auth.scoped_tokens import is_token_id
from compute_space.core.auth.scoped_tokens import token_services
from compute_space.core.callers import caller_name
from compute_space.core.service_interface.links import refresh_stale_links
from compute_space.core.service_interface.provider import ServiceProvider
from compute_space.core.service_interface.services import clear_default
from compute_space.core.service_interface.services import list_all_service_providers
from compute_space.core.service_interface.services import list_local_service_providers
from compute_space.core.service_interface.services import set_default
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.auth.auth import require_owner_or_service_caller_auth
from compute_space.web.auth.auth import require_service_caller_auth
from compute_space.web.auth.auth import scoped_token_id
from compute_space.web.auth.auth import verify_service_caller_auth


@attr.s(auto_attribs=True, frozen=True)
class DiscoverProvidersResponse:
    providers: list[ServiceProvider]


@attr.s(auto_attribs=True, frozen=True)
class OkResponse:
    ok: bool


@attr.s(auto_attribs=True, frozen=True)
class SetDefaultRequest:
    service_url: str
    app_id: str


@attr.s(auto_attribs=True, frozen=True)
class RemoveDefaultRequest:
    service_url: str


@get("/api/services/v2", guards=[require_owner_auth])
async def list_services_v2(db: NamedDependency[sqlite3.Connection]) -> list[ServiceProvider]:
    """List all registered V2 service providers."""
    return list_all_service_providers(db)


@get("/api/services/v2/providers", guards=[require_owner_or_service_caller_auth])
async def discover_providers(
    request: Request[Any, Any, Any], db: NamedDependency[sqlite3.Connection], service: FromQuery[str]
) -> DiscoverProvidersResponse:
    """Discover providers for a service.

    Wrapped in an object rather than returned as a bare list because consumer apps call this
    at runtime, so fields can be added later without breaking them.
    """
    if (token_id := scoped_token_id(request, db)) is not None:
        allowed = service in token_services(token_id, db)
        return DiscoverProvidersResponse(providers=list_local_service_providers(db, service) if allowed else [])
    await refresh_stale_links(service, db)
    return DiscoverProvidersResponse(providers=list_all_service_providers(db, service))


@attr.s(auto_attribs=True, frozen=True)
class AccessGrant:
    grant: WireGrant
    scope: str
    provider_app_id: str | None


@attr.s(auto_attribs=True, frozen=True)
class ServiceAccess:
    service_url: str
    grants: list[AccessGrant]
    providers: list[ServiceProvider]


@attr.s(auto_attribs=True, frozen=True)
class CallerAccessResponse:
    name: str
    services: list[ServiceAccess]


@get("/api/services/v2/access", guards=[require_service_caller_auth])
async def caller_access(
    request: Request[Any, Any, Any], db: NamedDependency[sqlite3.Connection]
) -> CallerAccessResponse:
    """What the calling app or scoped token can use: its services, their providers here, and its grants."""
    caller_id = verify_service_caller_auth(request)
    name = caller_name(caller_id, db)
    assert name is not None
    grants = get_all_permissions_v2(caller_id)
    service_urls = token_services(caller_id, db) if is_token_id(caller_id) else sorted({g.service_url for g in grants})
    return CallerAccessResponse(
        name=name,
        services=[
            ServiceAccess(
                service_url=url,
                grants=[AccessGrant(g.grant, g.scope, g.provider_app_id) for g in grants if g.service_url == url],
                providers=list_local_service_providers(db, url),
            )
            for url in service_urls
        ],
    )


@post("/api/services/v2/defaults", status_code=200, guards=[require_owner_auth], raises=[NotFoundException])
async def set_default_route(data: SetDefaultRequest, db: NamedDependency[sqlite3.Connection]) -> OkResponse:
    """Set the default provider for a service."""
    try:
        set_default(data.service_url, data.app_id, db)
    except LookupError as e:
        raise NotFoundException(detail="No such provider") from e
    return OkResponse(ok=True)


@delete("/api/services/v2/defaults", status_code=200, guards=[require_owner_auth])
async def remove_default(data: RemoveDefaultRequest, db: NamedDependency[sqlite3.Connection]) -> OkResponse:
    """Remove the default provider for a service, handing it back to the builtin if there is one."""
    clear_default(data.service_url, db)
    return OkResponse(ok=True)


api_services_v2_routes = Router(
    path="/",
    route_handlers=[list_services_v2, discover_providers, caller_access, set_default_route, remove_default],
)
