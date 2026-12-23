"""The ``X-OpenHost-*`` headers a provider is entitled to see about its caller.

The router is the sole authority for these — the proxy strips any inbound copy — so they are built
in one place, whether the caller is an app going through the proxy or the router itself.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from urllib.parse import urlencode

from compute_space.core.app_id import ROUTER_APP_ID
from compute_space.core.app_id import ROUTER_APP_NAME
from compute_space.core.auth.permissions_v2 import get_granted_permissions_v2
from compute_space.core.callers import caller_name
from compute_space.core.domains import Domain
from compute_space.core.domains import host_with_request_port
from compute_space.core.domains import primary_domain_or_none
from compute_space.core.service_interface.builtin_services import Permissions

CONSUMER_ID_HEADER = "X-OpenHost-Consumer-Id"
CONSUMER_NAME_HEADER = "X-OpenHost-Consumer-Name"
PERMISSIONS_HEADER = "X-OpenHost-Permissions"


def consumer_headers(consumer_id: str, consumer_name: str, permissions: Permissions) -> list[tuple[str, str]]:
    """Identity + grants, as the provider will receive them.

    Providers get both names: the human-readable one (good for logs and UI) and the stable app_id
    (good for keying stored data that should survive a rename).
    """
    return [
        (CONSUMER_ID_HEADER, consumer_id),
        (CONSUMER_NAME_HEADER, consumer_name),
        (PERMISSIONS_HEADER, json.dumps(permissions)),
    ]


def router_consumer_headers(permissions: Permissions) -> list[tuple[str, str]]:
    """The same headers for the router's own calls.  It has no app token, but it is the authority
    for these headers in the first place, so it asserts what the proxy would have injected."""
    return consumer_headers(ROUTER_APP_ID, ROUTER_APP_NAME, permissions)


def caller_headers(
    consumer_app_id: str, service_url: str, provider_app_id: str, db: sqlite3.Connection
) -> list[tuple[str, str]]:
    """The headers for an app's or scoped token's call, with its grants filtered to this provider."""
    name = caller_name(consumer_app_id, db)
    assert name is not None
    return consumer_headers(consumer_app_id, name, grants_for_provider(consumer_app_id, service_url, provider_app_id))


def grants_for_provider(consumer_app_id: str, service_url: str, provider_app_id: str) -> Permissions:
    """The consumer's grants that apply to this provider: global-scoped ones plus app-scoped ones
    aimed at it.  ``provider_app_id`` is dropped from each entry — the provider already knows it is
    the addressee."""
    grants = get_granted_permissions_v2(consumer_app_id, service_url)
    return [
        {"grant": g.grant, "scope": g.scope}
        for g in grants
        if g.scope == "global" or g.provider_app_id == provider_app_id
    ]


def approve_grant_url(
    consumer_app_id: str,
    service_url: str,
    grant: Any,
    db: sqlite3.Connection,
    browsing_netloc: str | None = None,
    linked_provider_id: str | None = None,
) -> str:
    """The owner-facing page (on the router) for approving a grant a provider asked for.

    With ``linked_provider_id`` the grant is for that linked provider only.

    Built on the domain the owner is actually browsing — ``browsing_netloc`` is the consumer
    app's ``Origin`` authority on a browser-driven call — so it stays on their domain rather
    than jumping to the canonical primary.  A server-side call has no Origin, so
    ``browsing_netloc`` is None and we fall back to the primary.  Scheme follows the zone so a
    plain-http (``.local``) instance builds a correct URL.
    """
    # urlencode each value: service_url contains "/" and ":", grant is JSON with "{", "}", ","
    # and '"' — all of which break query-string parsing if interpolated raw.
    params = {"app": consumer_app_id, "service": service_url, "grant": json.dumps(grant, sort_keys=True)}
    if linked_provider_id is not None:
        params["linked_provider"] = linked_provider_id
    query = urlencode(params)
    approve_path = f"/approve-permissions-v2?{query}"
    matched = Domain.match(db, browsing_netloc) if browsing_netloc else None
    if matched is not None:
        # Browser-driven: keep the owner's domain and the access port they arrived on.
        host = host_with_request_port(matched.name_no_port, browsing_netloc or "")
        return f"{matched.scheme}://{host}{approve_path}"
    # Server-side (or an origin we don't recognize): the canonical primary, its configured name
    # verbatim so a port baked into the primary (e.g. `lvh.me:8080`) is preserved.
    primary = primary_domain_or_none(db)
    if primary is None:
        return approve_path
    return f"{primary.scheme}://{primary.name}{approve_path}"
