"""Services the router provides itself, rather than proxying to an app.

A builtin is an ASGI app: the same thing an app provider is, minus the socket, so nothing here
defines a request/response contract of its own.
"""

from __future__ import annotations

from typing import Any

import attr

from compute_space.core.app_id import ROUTER_APP_ID
from compute_space.core.app_id import ROUTER_APP_NAME
from compute_space.core.auth.platform_grants import PLATFORM_SERVICE_URL
from compute_space.core.proxy_target import AsgiApp
from compute_space.core.proxy_target import AsgiReceive
from compute_space.core.proxy_target import AsgiScope
from compute_space.core.proxy_target import AsgiSend
from compute_space.core.service_interface.provider import ServiceProvider

# Permission entries stay in wire form (``{"grant": ..., "scope": ...}``) everywhere outside the
# service that issued them: a grant payload is defined by that service, so only it can read one.
Permissions = list[dict[str, Any]]


@attr.s(auto_attribs=True, frozen=True)
class BuiltinService:
    service_url: str
    version: str
    app: AsgiApp


APP_DEFINITIONS_SERVICE_URL = "github.com/cloud-in-a-bottle/cloud-in-a-bottle/services/app-definitions"


async def _app_definitions(scope: AsgiScope, receive: AsgiReceive, send: AsgiSend) -> None:
    # Import at dispatch to break the registry -> adapter -> service resolver -> registry cycle.
    from compute_space.web.routes.api.app_definitions import app_definitions_service_app  # noqa: PLC0415

    await app_definitions_service_app(scope, receive, send)  # type: ignore[arg-type]


async def _platform(scope: AsgiScope, receive: AsgiReceive, send: AsgiSend) -> None:
    from compute_space.web.routes.api.platform import platform_service_app  # noqa: PLC0415

    await platform_service_app(scope, receive, send)  # type: ignore[arg-type]


BUILTIN_SERVICES: tuple[BuiltinService, ...] = (
    BuiltinService(service_url=APP_DEFINITIONS_SERVICE_URL, version="0.1.0", app=_app_definitions),
    BuiltinService(service_url=PLATFORM_SERVICE_URL, version="0.1.0", app=_platform),
)


def builtin_by_url(service_url: str) -> BuiltinService | None:
    """The router's own implementation of a service, if it has one.

    A registry lookup and nothing more — whether it *should* serve a given call is
    ``default_provider_id_for_service``'s question, so the two can't answer it differently.
    """
    return next((s for s in BUILTIN_SERVICES if s.service_url == service_url), None)


def builtin_as_provider(builtin: BuiltinService, is_default: bool) -> ServiceProvider:
    """A builtin as the owner sees it.  Always running — it is us — and served from the root."""
    return ServiceProvider(
        service_url=builtin.service_url,
        app_id=ROUTER_APP_ID,
        app_name=ROUTER_APP_NAME,
        service_version=builtin.version,
        endpoint="/",
        status="running",
        is_default=is_default,
    )
