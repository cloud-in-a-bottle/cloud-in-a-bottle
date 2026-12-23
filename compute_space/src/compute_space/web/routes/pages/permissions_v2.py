import json
import sqlite3
from urllib.parse import urlsplit

from litestar import Router
from litestar import get
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.exceptions import ValidationException
from litestar.response import Template

from compute_space.core.auth.permissions_v2 import get_granted_permissions_v2
from compute_space.core.auth.platform_grants import accessible_app_id
from compute_space.core.callers import caller_name
from compute_space.core.domains import Domain
from compute_space.core.service_interface.links import enabled_linked_providers
from compute_space.web.auth.auth import require_owner_auth


def _approval_return_url(url: str | None, db: sqlite3.Connection) -> str | None:
    if not url or url.startswith("//") or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None
    try:
        parsed = urlsplit(url)
        _ = parsed.port  # Access validates the port's syntax and range.
        if not parsed.scheme and not parsed.netloc:
            return url
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and not parsed.username
            and not parsed.password
            and Domain.match(db, parsed.hostname) is not None
        ):
            return url
    except ValueError:
        pass
    return None


@get(
    "/approve-permissions-v2",
    guards=[require_owner_auth],
    raises=[ValidationException, NotFoundException],
)
async def approve_permissions_v2(
    db: NamedDependency[sqlite3.Connection],
    app: str,
    service: str,
    grant: str,
    return_to: str | None = None,
    linked_provider: str | None = None,
) -> Template:
    """Owner-facing page: grant or deny a V2 permission request."""
    name = caller_name(app, db)
    if name is None:
        raise NotFoundException(detail="App not found")

    try:
        grant_parsed = json.loads(grant)
    except json.JSONDecodeError as e:
        raise ValidationException(detail="Invalid grant JSON") from e

    linked = None
    if linked_provider is not None:
        linked = next((p for p in enabled_linked_providers(service, db) if p.provider_id == linked_provider), None)
        if linked is None:
            raise NotFoundException(detail="Linked service not found")

    existing = get_granted_permissions_v2(app, service)
    already_granted = any(
        g.grant == grant_parsed and (g.scope == "global" or g.provider_app_id == linked_provider) for g in existing
    )

    opened_app_name = None
    if (opened_app_id := accessible_app_id(service, grant_parsed)) is not None:
        opened = db.execute("SELECT name FROM apps WHERE app_id = ?", (opened_app_id,)).fetchone()
        if opened is None:
            raise NotFoundException(detail="App not found")
        opened_app_name = opened["name"]

    return Template(
        template_name="approve_permissions_v2.html",
        context={
            "app_id": app,
            "app_name": name,
            "linked": linked,
            "opened_app_name": opened_app_name,
            "service_url": service,
            "grant": grant_parsed,
            "grant_json": grant,
            "already_granted": already_granted,
            "redirect_url": _approval_return_url(return_to, db),
        },
    )


pages_permissions_v2_routes = Router(path="/", route_handlers=[approve_permissions_v2])
