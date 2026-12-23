"""V2 cross-app service proxy: git-URL-based service identity, versioned routing,
provider-side permission validation.

Routes:
    OPTIONS /api/services/v2/call/{shortname}/{rest:path} — CORS preflight
    *       /api/services/v2/call/{shortname}/{rest:path} — proxied call
    WS      /api/services/v2/call/{shortname}/{rest:path} — proxied WS call

The same three exist under /api/services/v2/call-by-url/{rest:path}, where headers name the service instead of a
manifest shortname.

The HTTP call route proxies the response back to the client.  Small responses
(including 403s) are automatically buffered by ``proxy_http_request``, so we
can inspect and inject ``grant_url`` into ``permission_required`` payloads
before relaying them.

CORS:
- we need to handle CORS so that cross-origin service requests are allowed for client-side requests from the user's browser.
- this involves responding to the preflight OPTIONS request, and also adding CORS headers to the proxied response.
- the receiving app will not see or interact with this.
"""

import json
import re
import sqlite3
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote
from urllib.parse import unquote

import attr
from litestar import HttpMethod
from litestar import MediaType
from litestar import Request
from litestar import Router
from litestar import WebSocket
from litestar import route
from litestar import websocket
from litestar.connection import ASGIConnection
from litestar.datastructures import MutableScopeHeaders
from litestar.di import NamedDependency
from litestar.exceptions import ClientException
from litestar.exceptions import HTTPException
from litestar.exceptions import NotAuthorizedException
from litestar.exceptions import NotFoundException
from litestar.exceptions import PermissionDeniedException
from litestar.exceptions import ServiceUnavailableException
from litestar.exceptions import ValidationException
from litestar.openapi import ResponseSpec
from litestar.params import FromPath
from litestar.response import Response
from litestar.response.base import ASGIResponse

from compute_space.core.apps import is_request_path_within
from compute_space.core.auth.scoped_tokens import is_token_id
from compute_space.core.auth.scoped_tokens import token_services
from compute_space.core.domains import Domain
from compute_space.core.proxy_target import InProcess
from compute_space.core.proxy_target import ProxyTarget
from compute_space.core.service_interface.headers import approve_grant_url
from compute_space.core.service_interface.headers import caller_headers
from compute_space.core.service_interface.headers import grants_for_provider
from compute_space.core.service_interface.links import enabled_linked_providers
from compute_space.core.service_interface.links import is_linked_provider_id
from compute_space.core.service_interface.links import missing_grant
from compute_space.core.service_interface.links import refresh_stale_links
from compute_space.core.service_interface.links import resolve_linked_provider
from compute_space.core.service_interface.provider import ProviderUnavailable
from compute_space.core.service_interface.resolve import resolve_provider
from compute_space.core.service_interface.services import default_provider_id_for_service
from compute_space.core.service_interface.services import lookup_service_by_manifest_shortname
from compute_space.web.auth.auth import get_connection_origin
from compute_space.web.auth.auth import require_service_caller_auth
from compute_space.web.auth.auth import verify_service_caller_auth
from compute_space.web.helpers.linked_service import CALL_BY_URL_PATH
from compute_space.web.helpers.linked_service import call_linked_service
from compute_space.web.helpers.proxy import proxy_http_request
from compute_space.web.helpers.proxy import proxy_websocket_request

_CALL_PATH = "/api/services/v2/call/{shortname:str}/{rest:path}"
SERVICE_HEADER = "X-OpenHost-Service"
SERVICE_VERSION_HEADER = "X-OpenHost-Service-Version"
_CORS_ALLOWED_HEADERS = f"Content-Type, Authorization, {SERVICE_HEADER}, {SERVICE_VERSION_HEADER}, X-OpenHost-Provider"
_CORS_ORIGIN_RE = re.compile(r"https?://(?P<hostname>[a-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?", re.IGNORECASE | re.ASCII)
_HTTP_METHODS = [
    HttpMethod.GET,
    HttpMethod.POST,
    HttpMethod.PUT,
    HttpMethod.DELETE,
    HttpMethod.PATCH,
    HttpMethod.HEAD,
]


def _inject_grant_url_if_global(
    response: ASGIResponse,
    service_url: str,
    consumer_app_id: str,
    db: sqlite3.Connection,
    request: Request[Any, Any, Any],
) -> ASGIResponse:
    """If the provider's 403 body is ``permission_required`` with a global-scoped
    grant request, decorate it with ``grant_url`` pointing at the owner-facing
    approval page.  The provider populates ``grant_url`` itself for app-scoped
    grants — this only handles the global case."""
    raw = response.body if isinstance(response.body, bytes) else response.body.encode("utf-8")
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return response

    required_grant = body.get("required_grant") if isinstance(body, dict) else None
    if not isinstance(required_grant, dict):
        return response
    if required_grant.get("scope", "global") != "global":
        return response
    grant = required_grant.get("grant")
    if not isinstance(grant, (str, dict)):
        return response

    # The browsing authority comes from the consumer app's Origin header on a browser-driven
    # call, so the approval URL keeps the owner's domain + access port; a server-side call has
    # no Origin and falls back to the primary (see ``approve_grant_url``).
    required_grant["grant_url"] = approve_grant_url(
        consumer_app_id, service_url, grant, db, get_connection_origin(request)
    )

    return ASGIResponse(
        body=json.dumps(body).encode(),
        status_code=403,
        headers=list(_carry_response_headers(response.headers)),
        media_type=MediaType.JSON,
    )


def _carry_response_headers(headers: MutableScopeHeaders) -> Iterable[tuple[str, str]]:
    """Forward provider headers except framing ones that ASGIResponse owns itself."""
    for k, v in headers.items():
        if k.lower() in ("content-length", "content-type"):
            continue
        yield k, v


def _cors_origin_hostname(origin: str) -> str | None:
    """Accept scheme://host[:port] HTTP(S) origins, as browsers send them, with a port in 0–65535.

    Validate the entire field before reflecting it in CORS headers; get_connection_origin
    only extracts the host and would also accept URLs containing credentials, paths, or queries.
    """
    match = _CORS_ORIGIN_RE.fullmatch(origin)
    if match is None:
        return None
    port = match.group("port")
    if port is not None and int(port) > 65535:
        return None
    return match.group("hostname").lower()


def _cors_headers(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, PATCH, OPTIONS",
        "Access-Control-Allow-Headers": _CORS_ALLOWED_HEADERS,
    }


def _add_cors_response_headers(response: ASGIResponse, request: Request[Any, Any, Any]) -> None:
    origin = request.headers.get("Origin", None)
    if origin:
        for k, v in _cors_headers(origin).items():
            response.headers.add(k, v)


def _add_api_only_response_headers(response: ASGIResponse) -> None:
    """Service responses are data for the calling app: a browser must not treat one as a router page."""
    response.headers.add("Content-Security-Policy", "sandbox")
    response.headers.add("X-Content-Type-Options", "nosniff")


@route(_CALL_PATH, http_method=[HttpMethod.OPTIONS], raises=[PermissionDeniedException])
async def service_call_cors(
    request: Request[Any, Any, Any],
    shortname: FromPath[str],
    rest: FromPath[str],
    db: NamedDependency[sqlite3.Connection],
) -> Response[str]:
    return _preflight_response(request, db)


def _preflight_response(request: Request[Any, Any, Any], db: sqlite3.Connection) -> Response[str]:
    """Answer CORS preflights for app-shaped origins without revealing which apps are installed."""
    origin = request.headers.get("Origin", None)
    if origin is None or (host := _cors_origin_hostname(origin)) is None:
        raise PermissionDeniedException(detail="Forbidden")
    domain = Domain.match(db, host)
    if domain is None or domain.app_name_from_hostname(host) is None:
        raise PermissionDeniedException(detail="Forbidden")
    return Response(content="", status_code=204, headers=_cors_headers(origin))


@route(f"{CALL_BY_URL_PATH}/{{rest:path}}", http_method=[HttpMethod.OPTIONS], raises=[PermissionDeniedException])
async def service_call_by_url_cors(
    request: Request[Any, Any, Any], rest: FromPath[str], db: NamedDependency[sqlite3.Connection]
) -> Response[str]:
    return _preflight_response(request, db)


@attr.s(auto_attribs=True, frozen=True)
class CalledService:
    """The service a caller asked for."""

    service_url: str
    version_specifier: str


def _called_service(
    connection: ASGIConnection[Any, Any, Any, Any], caller_id: str, shortname: str | None, db: sqlite3.Connection
) -> CalledService:
    """The service named by the caller's manifest shortname, or by the request's headers if ``shortname`` is None."""
    if shortname is None:
        service_url = connection.headers.get(SERVICE_HEADER)
        if not service_url:
            raise ValidationException(detail=f"The {SERVICE_HEADER} header is required")
        called = CalledService(service_url, connection.headers.get(SERVICE_VERSION_HEADER) or ">=0")
    else:
        try:
            called = CalledService(*lookup_service_by_manifest_shortname(caller_id, shortname, db))
        except LookupError as e:
            raise NotFoundException(detail=str(e), extra={"code": "shortname_not_declared"}) from e
    if is_token_id(caller_id) and called.service_url not in token_services(caller_id, db):
        raise PermissionDeniedException(
            detail=f"This token can't use '{called.service_url}'", extra={"code": "service_not_allowed"}
        )
    return called


def _path_within(endpoint: str, rest: str) -> str:
    """``rest`` under ``endpoint``, percent-encoded. Raises ValidationException if it would leave it."""
    try:
        root = unquote("/" + endpoint.strip("/"), errors="strict")
    except UnicodeDecodeError as e:
        raise ValidationException(detail="Invalid service endpoint") from e
    # `rest` is captured as "/sub/path" (leading slash); fold into the provider's endpoint.
    path = quote(root.rstrip("/"), safe="/") + "/" + quote(rest.lstrip("/"), safe="/%")
    if not is_request_path_within(path.encode("ascii"), [root]):
        raise ValidationException(detail="Invalid service path")
    return path


@attr.s(auto_attribs=True, frozen=True)
class ServiceRequest:
    target: ProxyTarget
    target_path: str
    extra_headers: list[tuple[str, str]]


def _local_service_request(
    caller_id: str, called: CalledService, rest: str, db: sqlite3.Connection, provider_app_id: str | None
) -> ServiceRequest:
    try:
        provider = resolve_provider(called.service_url, called.version_specifier, db, provider_app_id=provider_app_id)
    except ProviderUnavailable as e:
        raise ServiceUnavailableException(detail=str(e), extra={"code": "service_not_available"}) from e
    return ServiceRequest(
        target=provider.target,
        target_path=_path_within(provider.endpoint, rest),
        extra_headers=caller_headers(caller_id, called.service_url, provider.app_id, db),
    )


def _uses_linked_provider(
    caller_id: str, called: CalledService, provider_id: str | None, db: sqlite3.Connection
) -> bool:
    """A call leaves this instance only if the caller names a linked provider, or nothing here provides the service.

    Scoped tokens never do, so an instance that links here can't reach the ones this one links to.
    """
    if is_token_id(caller_id):
        return False
    if provider_id is not None:
        return is_linked_provider_id(provider_id)
    return default_provider_id_for_service(called.service_url, db) is None and bool(
        enabled_linked_providers(called.service_url, db)
    )


async def _call_linked_provider(
    request: Request[Any, Any, Any],
    caller_id: str,
    called: CalledService,
    rest: str,
    db: sqlite3.Connection,
    provider_id: str | None,
) -> ASGIResponse:
    await refresh_stale_links(called.service_url, db)
    try:
        provider = resolve_linked_provider(called.service_url, called.version_specifier, db, provider_id)
    except ProviderUnavailable as e:
        raise ServiceUnavailableException(detail=str(e), extra={"code": "service_not_available"}) from e

    held = grants_for_provider(caller_id, called.service_url, provider.provider_id)
    needed = missing_grant(provider, [g["grant"] for g in held])
    if needed is not None:
        grant_url = approve_grant_url(
            caller_id, called.service_url, needed, db, get_connection_origin(request), provider.provider_id
        )
        required = {"grant": needed, "scope": "app", "grant_url": grant_url}
        body = json.dumps({"error": "permission_required", "required_grant": required}).encode()
        return ASGIResponse(body=body, status_code=403, media_type=MediaType.JSON)
    return await call_linked_service(request, provider, called.version_specifier, _path_within("/", rest))


async def _handle_call(
    request: Request[Any, Any, Any], shortname: str | None, rest: str, db: sqlite3.Connection
) -> ASGIResponse:
    caller_id = verify_service_caller_auth(request)
    provider_id = request.headers.get("X-OpenHost-Provider") or None
    called = _called_service(request, caller_id, shortname, db)

    if _uses_linked_provider(caller_id, called, provider_id, db):
        response = await _call_linked_provider(request, caller_id, called, rest, db, provider_id)
    else:
        resolved = _local_service_request(caller_id, called, rest, db, provider_id)
        response = await proxy_http_request(
            request,
            target=resolved.target,
            override_path=resolved.target_path,
            extra_headers=resolved.extra_headers,
        )
        if response.status_code == 403:
            response = _inject_grant_url_if_global(response, called.service_url, caller_id, db, request)

    _add_cors_response_headers(response, request)
    _add_api_only_response_headers(response)
    return response


_CALL_RAISES: list[type[HTTPException]] = [
    NotFoundException,
    ServiceUnavailableException,
    ClientException,
    NotAuthorizedException,
    PermissionDeniedException,
    ValidationException,
]
_CALL_RESPONSES = {
    502: ResponseSpec(data_container=str, media_type=MediaType.TEXT, description="The provider app is unavailable."),
    504: ResponseSpec(data_container=str, media_type=MediaType.TEXT, description="The provider app timed out."),
}


@route(
    _CALL_PATH,
    http_method=_HTTP_METHODS,
    guards=[require_service_caller_auth],
    raises=_CALL_RAISES,
    responses=_CALL_RESPONSES,
)
async def service_call(
    shortname: FromPath[str],
    rest: FromPath[str],
    request: Request[Any, Any, Any],
    db: NamedDependency[sqlite3.Connection],
) -> ASGIResponse:
    """Proxy a request to the provider declared under <shortname> in the
    consumer's manifest.
    """
    return await _handle_call(request, shortname, rest, db)


@route(
    f"{CALL_BY_URL_PATH}/{{rest:path}}",
    http_method=_HTTP_METHODS,
    guards=[require_service_caller_auth],
    raises=_CALL_RAISES,
    responses=_CALL_RESPONSES,
)
async def service_call_by_url(
    rest: FromPath[str], request: Request[Any, Any, Any], db: NamedDependency[sqlite3.Connection]
) -> ASGIResponse:
    """Proxy a request to a provider of the service named by the X-OpenHost-Service header, which needn't be in the
    caller's manifest."""
    return await _handle_call(request, None, rest, db)


async def _handle_ws_call(
    socket: WebSocket[Any, Any, Any], shortname: str | None, rest: str, db: sqlite3.Connection
) -> None:
    async def refuse(code: int, reason: str) -> None:
        await socket.accept()
        await socket.close(code=code, reason=reason)

    # not using guards bc they currently only return HTTP exceptions
    try:
        caller_id = verify_service_caller_auth(socket)
    except NotAuthorizedException:
        return await refuse(4401, "Missing or invalid authorization")

    provider_id = socket.headers.get("X-OpenHost-Provider") or None
    try:
        called = _called_service(socket, caller_id, shortname, db)
        if _uses_linked_provider(caller_id, called, provider_id, db):
            return await refuse(4503, "Services on a linked instance don't support websockets")
        resolved = _local_service_request(caller_id, called, rest, db, provider_id)
    except ValidationException as e:
        return await refuse(4400, e.detail)
    except PermissionDeniedException as e:
        return await refuse(4403, e.detail)
    except NotFoundException as e:
        return await refuse(4404, e.detail)
    except ServiceUnavailableException as e:
        return await refuse(4503, e.detail)

    if isinstance(resolved.target, InProcess):
        return await refuse(4503, "This service is provided in-process and has no websocket endpoint")

    await proxy_websocket_request(
        socket,
        target_port=resolved.target.port,
        override_path=resolved.target_path,
        extra_headers=resolved.extra_headers,
    )


@websocket(_CALL_PATH)
async def service_call_ws(
    socket: WebSocket[Any, Any, Any],
    shortname: FromPath[str],
    rest: FromPath[str],
    db: NamedDependency[sqlite3.Connection],
) -> None:
    """WebSocket variant of ``service_call``"""
    await _handle_ws_call(socket, shortname, rest, db)


@websocket(f"{CALL_BY_URL_PATH}/{{rest:path}}")
async def service_call_by_url_ws(
    socket: WebSocket[Any, Any, Any], rest: FromPath[str], db: NamedDependency[sqlite3.Connection]
) -> None:
    """WebSocket variant of ``service_call_by_url``"""
    await _handle_ws_call(socket, None, rest, db)


# ─── Router ─────────────────────────────────────────────────────────────────


services_v2_routes = Router(
    path="/",
    # The preflight handlers MUST come before the call handlers: Litestar v2.21.1 has a
    # bug where registering a non-OPTIONS handler first causes an auto-generated
    # OPTIONS handler to be appended, which then silently overwrites any explicit
    # OPTIONS handler via last-writer-wins in route_handler_method_map.
    route_handlers=[
        service_call_cors,
        service_call_by_url_cors,
        service_call,
        service_call_by_url,
        service_call_ws,
        service_call_by_url_ws,
    ],
)
