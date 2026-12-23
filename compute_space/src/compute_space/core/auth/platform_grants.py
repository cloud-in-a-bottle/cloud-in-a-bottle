"""Grants for the platform itself. The router enforces these, where an app provider would enforce its own."""

from compute_space.core.auth.permissions_v2 import Grant
from compute_space.core.auth.permissions_v2 import get_granted_permissions_v2

PLATFORM_SERVICE_URL = "github.com/cloud-in-a-bottle/cloud-in-a-bottle/services/platform"
_ACCESS_APP = "access_app"


def access_app_grant(app_id: str) -> Grant:
    """Act as the owner within one app."""
    return {"capability": _ACCESS_APP, "app_id": app_id}


def accessible_app_id(service_url: str, grant: Grant) -> str | None:
    """The app this grant opens, if it is an access_app grant."""
    if service_url != PLATFORM_SERVICE_URL or not isinstance(grant, dict) or grant.get("capability") != _ACCESS_APP:
        return None
    app_id = grant.get("app_id")
    return app_id if isinstance(app_id, str) and grant == access_app_grant(app_id) else None


def can_access_app(consumer_id: str, app_id: str) -> bool:
    return any(
        g.scope == "global" and accessible_app_id(PLATFORM_SERVICE_URL, g.grant) == app_id
        for g in get_granted_permissions_v2(consumer_id, PLATFORM_SERVICE_URL)
    )
