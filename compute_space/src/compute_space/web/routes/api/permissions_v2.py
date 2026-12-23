"""Owner-facing CRUD + provider-app grant endpoint for v2 permissions."""

import sqlite3
from typing import Annotated
from typing import Any

import attr
from litestar import MediaType
from litestar import Request
from litestar import Response
from litestar import Router
from litestar import get
from litestar import post
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.exceptions import PermissionDeniedException
from litestar.exceptions import ValidationException
from litestar.params import Body
from litestar.params import FromQuery

from compute_space.core.auth.permissions_v2 import WireGrant
from compute_space.core.auth.permissions_v2 import get_all_permissions_v2
from compute_space.core.auth.permissions_v2 import grant_permission_v2
from compute_space.core.auth.permissions_v2 import revoke_permission_v2
from compute_space.core.callers import find_caller_id_by_name
from compute_space.core.service_interface.links import enabled_linked_providers
from compute_space.web.auth.auth import require_app_auth
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.auth.auth import verify_app_auth


@get("/api/permissions/v2", guards=[require_owner_auth], sync_to_thread=False)
def list_permissions_v2(app_id: FromQuery[str | None] = None) -> list[dict[str, Any]]:
    """List all V2 permissions, optionally filtered by app_id."""
    return [attr.asdict(p) for p in get_all_permissions_v2(app_id)]


@post(
    "/api/permissions/v2/grant_global_scoped",
    guards=[require_owner_auth],
    status_code=200,
    sync_to_thread=False,
    raises=[ValidationException],
)
def grant_global_scoped(
    data: Annotated[dict[str, Any], Body(media_type=MediaType.JSON)],
) -> Response[dict[str, Any]]:
    """Grant a global-scoped V2 permission (owner-authed)."""
    app_id = data.get("app_id")
    service_url = data.get("service_url")
    grant_payload = data.get("grant")
    if not app_id or not service_url or grant_payload is None:
        raise ValidationException(detail="app_id, service_url, and grant are required")

    grant_permission_v2(
        consumer_app_id=app_id,
        service_url=service_url,
        grant_payload=grant_payload,
        scope="global",
    )
    return Response(content={"ok": True})


@attr.s(auto_attribs=True, frozen=True)
class GrantLinkedRequest:
    app_id: str
    service_url: str
    grant: WireGrant
    provider_app_id: str


@post(
    "/api/permissions/v2/grant_linked",
    guards=[require_owner_auth],
    status_code=200,
    raises=[ValidationException],
)
async def grant_linked(data: GrantLinkedRequest, db: NamedDependency[sqlite3.Connection]) -> Response[dict[str, Any]]:
    """Grant an app a permission for one linked provider only (owner-authed)."""
    if data.provider_app_id not in {p.provider_id for p in enabled_linked_providers(data.service_url, db)}:
        raise ValidationException(detail="No such linked provider")
    grant_permission_v2(data.app_id, data.service_url, data.grant, scope="app", provider_app_id=data.provider_app_id)
    return Response(content={"ok": True})


@post(
    "/api/permissions/v2/revoke",
    guards=[require_owner_auth],
    status_code=200,
    sync_to_thread=False,
    raises=[ValidationException, NotFoundException],
)
def revoke_v2(
    data: Annotated[dict[str, Any], Body(media_type=MediaType.JSON)],
) -> Response[dict[str, Any]]:
    """Revoke a V2 permission."""
    app_id = data.get("app_id")
    service_url = data.get("service_url")
    grant_payload = data.get("grant")
    if not app_id or not service_url or grant_payload is None:
        raise ValidationException(detail="app_id, service_url, and grant are required")

    revoked = revoke_permission_v2(
        consumer_app_id=app_id,
        service_url=service_url,
        grant_payload=grant_payload,
        scope=data.get("scope", "global"),
        provider_app_id=data.get("provider_app_id"),
    )
    if not revoked:
        raise NotFoundException(detail="Permission not found")
    return Response(content={"ok": True})


@post(
    "/api/permissions/v2/grant_app_scoped",
    guards=[require_app_auth],
    status_code=200,
    sync_to_thread=False,
    raises=[ValidationException, NotFoundException, PermissionDeniedException],
)
def grant_app_scoped(
    request: Request[Any, Any, Any],
    data: Annotated[dict[str, Any], Body(media_type=MediaType.JSON)],
    db: NamedDependency[sqlite3.Connection],
) -> Response[dict[str, Any]]:
    """Grant an app-scoped V2 permission, authenticated with the provider app's token.

    The calling app must be a registered provider for the specified service.
    The permission is automatically scoped to the calling provider app.

    Identify the consumer by ``consumer_app_name``.  The provider reaches this endpoint after
    telling the owner *which app* is asking, and the name is what it showed them — so keying the
    grant to the name makes a misleading consent screen unprofitable: name a different app and
    that app gets the access, name nothing real and the call 404s.  An id can't do that, since
    the provider is free to display one app's name while passing another's id.

    ``consumer_app_id`` is still accepted for providers written before this, and behaves as
    before.  Apps and the router upgrade independently, so it can't simply be dropped.
    """
    # ``require_app_auth`` already enforced this; verify_app_auth re-derives
    # the app_id for us (it returns the resolved id, raising if missing).
    provider_app_id = verify_app_auth(request)

    service_url = data.get("service_url")
    grant_payload = data.get("grant")

    consumer_app_name = data.get("consumer_app_name")
    consumer_app_id: str | None
    if consumer_app_name:
        consumer_app_id = find_caller_id_by_name(consumer_app_name, db)
        if consumer_app_id is None:
            raise NotFoundException(detail=f"No app named '{consumer_app_name}'")
    else:
        consumer_app_id = data.get("consumer_app_id")

    if not consumer_app_id or not service_url or grant_payload is None:
        raise ValidationException(detail="consumer_app_name (or consumer_app_id), service_url, and grant are required")

    # Verify the calling app is actually a registered provider for this
    # service.  Without this check any app with a token could grant
    # permissions for services it doesn't provide.
    is_provider = db.execute(
        "SELECT 1 FROM service_providers_v2 WHERE service_url = ? AND app_id = ?",
        (service_url, provider_app_id),
    ).fetchone()
    if not is_provider:
        raise PermissionDeniedException(detail=f"App {provider_app_id} is not a registered provider for {service_url}")

    grant_permission_v2(
        consumer_app_id=consumer_app_id,
        service_url=service_url,
        grant_payload=grant_payload,
        scope="app",
        provider_app_id=provider_app_id,
    )
    return Response(content={"ok": True})


api_permissions_v2_routes = Router(
    path="/",
    route_handlers=[
        list_permissions_v2,
        grant_global_scoped,
        grant_linked,
        revoke_v2,
        grant_app_scoped,
    ],
)
