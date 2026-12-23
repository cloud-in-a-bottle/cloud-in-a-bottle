# note: we don't need to handle CORS in the main auth path because the only cross-origin requests we allow are
# full-page navigations, which don't use CORS. cross-origin fetches go thru the services interface, which
# handles its own CORS.
import hmac
import sqlite3
from contextlib import closing
from typing import Any
from urllib.parse import quote
from urllib.parse import urlparse

from litestar import Request
from litestar import Response
from litestar import WebSocket
from litestar.connection import ASGIConnection
from litestar.datastructures import Headers
from litestar.enums import MediaType
from litestar.enums import ScopeType
from litestar.exceptions import NotAuthorizedException
from litestar.exceptions import NotFoundException
from litestar.handlers.base import BaseRouteHandler
from litestar.response import Redirect

from compute_space.config import get_config
from compute_space.core.apps import App
from compute_space.core.apps import get_app_from_hostname
from compute_space.core.apps import is_guest_request_path
from compute_space.core.apps import is_public_request_path
from compute_space.core.auth.auth import SESSION_COOKIE_NAME
from compute_space.core.auth.auth import AuthenticatedAPIKey
from compute_space.core.auth.auth import AuthenticatedAccessor
from compute_space.core.auth.auth import AuthenticatedApp
from compute_space.core.auth.auth import AuthenticatedGuest
from compute_space.core.auth.auth import AuthenticatedOwner
from compute_space.core.auth.auth import AuthenticatedScopedToken
from compute_space.core.auth.auth import is_openhost_credential
from compute_space.core.auth.auth import validate_api_token
from compute_space.core.auth.auth import validate_app_token
from compute_space.core.auth.auth import validate_scoped_token
from compute_space.core.auth.auth import validate_session_token
from compute_space.core.auth.guests import guest_can_access_app
from compute_space.core.auth.platform_grants import can_access_app
from compute_space.core.domains import Domain
from compute_space.core.domains import host_with_request_port
from compute_space.db import get_db
from compute_space.web.auth.confirm_navigation import NavigationConfirmationRequired
from compute_space.web.auth.confirm_navigation import confirm_navigation_response
from compute_space.web.helpers.zone import ZONE_SCOPE_KEY
from compute_space.web.helpers.zone import zone_for_request

AnyConnection = ASGIConnection[Any, Any, Any, Any]


# stripped by the proxy along with every other X-OpenHost-* header, so it can never reach an app.
OPENHOST_AUTHORIZATION_HEADER = "X-OpenHost-Authorization"


def _get_bearer_tokens(headers: Headers, name: str = "Authorization") -> list[str]:
    """Every non-blank token from ``<name>: Bearer <token>`` headers, in order."""
    tokens: list[str] = []
    for key, value in headers.multi_items():
        if key.lower() == name.lower() and value.lower().startswith("bearer "):
            if token := value[7:].strip():
                tokens.append(token)
    return tokens


def _get_bearer_token_if_set(connection: AnyConnection) -> str | None:
    # when the OpenHost header is set we don't fall back, so a malformed one fails closed.
    if connection.headers.get(OPENHOST_AUTHORIZATION_HEADER):
        tokens = _get_bearer_tokens(connection.headers, OPENHOST_AUTHORIZATION_HEADER)
    else:
        tokens = _get_bearer_tokens(connection.headers)
    return tokens[0] if tokens else None


def carries_openhost_credential(headers: Headers) -> bool:
    """True iff any ``Authorization: Bearer`` header carries a credential the router itself would accept."""
    tokens = _get_bearer_tokens(headers)
    if not tokens:
        # the common case by far -- don't pay for a DB connection.
        return False
    with closing(get_db()) as db:
        return any(is_openhost_credential(token, db) for token in tokens)


# what get_connection_origin returns for a present but hostless Origin, e.g. ``Origin: null``.
_OPAQUE_ORIGIN_TOKEN = "null"


def get_connection_origin(connection: AnyConnection) -> str | None:
    """gets and formats the origin header as "sub.example.com" or "sub.example.com:1234", no protocol or path, if set.
    port is included if non-default.
    returns None only if no Origin header is set at all.

    A *present* Origin that has no parseable host (notably ``Origin: null``, which browsers send from
    sandboxed/opaque contexts like ``<iframe sandbox>``) returns the literal token (e.g. ``"null"``)
    rather than None, so callers can't mistake a present cross-origin request for an absent header and
    wave it through. Such a token never equals a real ``host[:port]``, so origin-match checks fail
    closed.

    browsers have specific behaviors around the Origin header, which we rely on here.
    - it is set on all cross-origin requests, including from subdomains.
    - it is not set on all same-origin requests though
    - it includes the port if non-default (not 80 or 443).

    we don't use the Referer header here, as it's not intended for use in CORS type origin validation. it's only a
    fallback on plain-HTTP domains, see `_is_safe_for_cookie_auth_plain_http`.

    note sec-fetch-site is potentially preferred to Origin for some uses.
    """
    raw = connection.headers.get("Origin")
    if raw is None:
        return None
    return _url_host(raw)


def _url_host(raw: str) -> str:
    """``host`` or ``host:port`` of an Origin or Referer value, or a non-matching token if it has no parseable host."""
    try:
        parsed = urlparse(raw)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return _OPAQUE_ORIGIN_TOKEN
    if not host:
        # present but opaque/unparseable (e.g. "null"): return a non-matching token, not None.
        return raw.strip().lower() or _OPAQUE_ORIGIN_TOKEN
    return f"{host}:{port}" if port else host


def _http_origin(raw: str, *, referer: bool = False) -> tuple[str, str, int] | None:
    """Parse an HTTP origin, allowing a full URL only for Referer evidence."""
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in raw):
        return None
    try:
        parsed = urlparse(raw)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None:
        return None
    if not referer and any(char in raw.partition("://")[2] for char in "/?#"):
        return None
    return parsed.scheme, host, port if port is not None else (80 if parsed.scheme == "http" else 443)


def _plain_http_zone(connection: AnyConnection) -> Domain | None:
    """The non-TLS Domain the request arrived on, if any. Only server-side domain config decides this."""
    zone = connection.scope.get(ZONE_SCOPE_KEY)
    return zone if isinstance(zone, Domain) and not zone.tls else None


def _is_safe_for_cookie_auth_http(connection: Request[Any, Any, Any], allow_cross_site_navigation: bool) -> bool:
    """HTTP path for `is_safe_for_cookie_auth`.

    Just using `Origin` is insufficient; Origin isn't set on some valid same-origin requests.
    Instead we use Sec-Fetch-Site:
    - `same-origin` (exact same host, ie same-app)
    - `same-site` (another app)
    - `cross-site` (another site)
    - `none` (typing URL in address bar, using bookmark, reloading the page.)

    We want to allow links to be clicked from elsewhere in the instance (dashboard, other apps).
    So we allow `same-site` GET/HEADs if Sec-Fetch-Dest == "document", which is only set on full-page
    navigations.

    `allow_cross_site_navigation` also allows `cross-site` full-page GET/HEADs (as SameSite=Lax would), so that
    eg OAuth redirects arrive authenticated.

    Browsers only send Fetch Metadata to secure origins, so plain-HTTP domains (LAN, `.local`) fall back to
    `_is_safe_for_cookie_auth_plain_http`, which may raise NavigationConfirmationRequired.
    """
    site = connection.headers.get("Sec-Fetch-Site")
    if site is None:
        return _is_safe_for_cookie_auth_plain_http(connection)
    if site in {"same-origin", "none"}:
        return True
    if (
        (site == "same-site" or (site == "cross-site" and allow_cross_site_navigation))
        and connection.scope["method"] in ("GET", "HEAD")
        and connection.headers.get("Sec-Fetch-Dest") == "document"
    ):
        return True
    return False


def _is_safe_for_cookie_auth_plain_http(connection: Request[Any, Any, Any]) -> bool:
    """Fetch Metadata fallback for plain-HTTP domains: require evidence the request came from this same origin.

    That's the Origin if present (sent on cross-origin requests and same-origin non-GETs; a foreign Origin isn't
    rescued by a matching Referer), else the Referer. Without `Sec-Fetch-Dest` we can't tell a navigation from an
    app's `<img>`, `<script>` or `<iframe>` load, so requests with neither are refused.

    A page load with no evidence (typed URL, bookmark, link from another app) raises NavigationConfirmationRequired
    instead, see `confirm_navigation_response`. A foreign site's Referer is refused outright, as Fetch Metadata does
    for cross-site requests on HTTPS.
    """
    zone = _plain_http_zone(connection)
    if zone is None:
        return False
    target = _http_origin(f"http://{connection.base_url.netloc}")
    if target is None:
        return False
    if (origin := connection.headers.get("Origin")) is not None:
        return _http_origin(origin) == target
    referer = connection.headers.get("Referer")
    referer_origin = _http_origin(referer, referer=True) if referer is not None else None
    if referer_origin == target:
        return True
    accept = connection.headers.get("Accept", "")
    if (
        connection.scope["method"] == "GET"
        and "text/html" in accept
        and "application/json" not in accept
        and (referer is None or (referer_origin is not None and zone.owns(referer_origin[1])))
    ):
        raise NavigationConfirmationRequired(detail="confirm this navigation to use cookie authentication")
    return False


def _is_safe_for_cookie_auth_websocket(connection: AnyConnection) -> bool:
    """Websocket-path for `is_safe_for_cookie_auth`

    Browsers always send a concrete Origin, so we just check it directly.
    """
    return get_connection_origin(connection) == connection.base_url.netloc


def is_safe_for_cookie_auth(connection: AnyConnection, *, allow_cross_site_navigation: bool = False) -> bool:
    """Whether the request is safe to allow cookie auth on.

    A malicious app could make a request from the owner's browser to another app on their instance,
    and by default their browser would send the user's instance auth cookies with this request,
    because both the origin and target are on the same site.

    We want to prevent such cross-app requests in general, with some narrow exceptions:
    - a full-page navigation/redirect is allowed - one app show a link to eg approve a permission in another app,
    and the user should be able to click this.
    """
    if connection.scope["type"] == ScopeType.WEBSOCKET:
        return _is_safe_for_cookie_auth_websocket(connection)
    if connection.scope["type"] == ScopeType.HTTP:
        return _is_safe_for_cookie_auth_http(
            Request(connection.scope, receive=connection.receive, send=connection.send), allow_cross_site_navigation
        )
    return False


def authenticate(connection: AnyConnection, db: sqlite3.Connection) -> AuthenticatedAccessor | None:
    """Resolve who is making this request, by trying each auth scheme in priority order.

    TODO: we should probs have some rate-limiting or other abuse mitigation here.
    """

    # session token in cookie
    if session_token := connection.cookies.get(SESSION_COOKIE_NAME):
        if authenticated_user := validate_session_token(session_token, db):
            return authenticated_user

    # api, scoped and app tokens are bearer tokens in X-OpenHost-Authorization, or the deprecated Authorization.
    if token := _get_bearer_token_if_set(connection):
        # api token
        if authenticated_api_token := validate_api_token(token, db):
            return authenticated_api_token

        # scoped api token
        if authenticated_scoped_token := validate_scoped_token(token, db):
            return authenticated_scoped_token

        # app token
        if authenticated_app := validate_app_token(token, db):
            return authenticated_app

    return None


def verify_owner_auth(connection: AnyConnection, *, allow_cross_site_navigation: bool = False) -> None:
    """Verify that the request is authenticated as an "owner" (either a user or an API key, with valid Origin).

    `allow_cross_site_navigation`: see `_is_safe_for_cookie_auth_http`.

    returns if authed; raises NotAuthorizedException if not authenticated.
    """
    db = get_db()
    accessor = authenticate(connection, db=db)

    if isinstance(accessor, AuthenticatedOwner):
        confirmation = None
        try:
            if is_safe_for_cookie_auth(connection, allow_cross_site_navigation=allow_cross_site_navigation):
                return
        except NavigationConfirmationRequired as exc:
            confirmation = exc
        # API credentials should work even when a browser also sends its
        # session cookie on a cross-origin request, such as an extension upload.
        if token := _get_bearer_token_if_set(connection):
            if validate_api_token(token, db) is not None:
                return
        if confirmation is not None:
            raise confirmation
        raise NotAuthorizedException(detail="cookie authentication is only valid for safe-origin requests")
    if isinstance(accessor, AuthenticatedAPIKey):
        # API key requests won't come from untrusted JS, so can be trusted regardless of origin.
        return
    raise NotAuthorizedException(detail="User or API key authentication required")


def verify_guest_auth(
    connection: AnyConnection, *, app: App | None = None, allow_cross_site_navigation: bool = False
) -> AuthenticatedGuest | None:
    """The guest whose session cookie this request carries, or None if it isn't a guest's.

    Raises NotAuthorizedException for a guest if ``app`` isn't shared with them or the path isn't one of its guest or
    public paths (checked first, so a guest can't probe for apps), or if the request isn't safe for cookie auth.
    """
    with closing(get_db()) as db:
        accessor = authenticate(connection, db=db)
        if not isinstance(accessor, AuthenticatedGuest):
            return None
        if app is not None:
            raw_path = connection.scope.get("raw_path")
            if not guest_can_access_app(db, accessor.user_id, app.app_id):
                raise NotAuthorizedException(detail="this app is not shared with you")
            if raw_path is None or not (is_guest_request_path(app, raw_path) or is_public_request_path(app, raw_path)):
                raise NotAuthorizedException(detail="this path is not open to guests")
    if not is_safe_for_cookie_auth(connection, allow_cross_site_navigation=allow_cross_site_navigation):
        raise NotAuthorizedException(detail="cookie authentication is only valid for safe-origin requests")
    return accessor


def verify_app_auth(connection: AnyConnection) -> str:
    """Verify that the request is authenticated as an "app" (either client-side, from app js, or server-side, from an app token).

    returns `app_id` if authed; raises NotAuthorizedException if not authenticated.
    """
    with closing(get_db()) as db:
        accessor = authenticate(connection, db=db)
        origin = get_connection_origin(connection)

        # app js calls the router with fetch, XHR or a websocket, never by loading a page or frame.
        is_navigation = connection.headers.get("Sec-Fetch-Mode") == "navigate"
        if isinstance(accessor, AuthenticatedOwner) and not is_navigation:
            if origin is not None and (app := get_app_from_hostname(origin, db)) is not None:
                # requests from app js come from the user's browser with the user's auth.
                # Origin will always be set by the browser on these cross-origin requests.
                return app.app_id
        if isinstance(accessor, AuthenticatedApp):
            # server-side app requests.
            return accessor.app_id
    raise NotAuthorizedException(detail="app authentication required")


def verify_service_caller_auth(connection: AnyConnection) -> str:
    """Verify that the request comes from something that can call services: an app, or a scoped API token.

    returns its caller id; raises NotAuthorizedException if not authenticated.
    """
    with closing(get_db()) as db:
        accessor = authenticate(connection, db=db)
    return accessor.token_id if isinstance(accessor, AuthenticatedScopedToken) else verify_app_auth(connection)


def scoped_token_id(connection: AnyConnection, db: sqlite3.Connection) -> str | None:
    accessor = authenticate(connection, db=db)
    return accessor.token_id if isinstance(accessor, AuthenticatedScopedToken) else None


def is_app_access_granted(connection: AnyConnection, app: App) -> bool:
    """Whether the request carries an app's or scoped token whose grants let it use ``app`` as the owner."""
    with closing(get_db()) as db:
        accessor = authenticate(connection, db=db)
    if isinstance(accessor, AuthenticatedScopedToken):
        return can_access_app(accessor.token_id, app.app_id)
    if isinstance(accessor, AuthenticatedApp):
        return can_access_app(accessor.app_id, app.app_id)
    return False


def require_owner_auth(connection: AnyConnection, _route_handler: BaseRouteHandler) -> None:
    """Adapt verify_owner_auth to be used as a route guard."""
    verify_owner_auth(connection)


def require_owner_auth_allowing_cross_site_navigation(
    connection: AnyConnection, _route_handler: BaseRouteHandler
) -> None:
    """`require_owner_auth`, also accepting the session cookie on full-page GETs from other sites."""
    verify_owner_auth(connection, allow_cross_site_navigation=True)


async def verify_owner_ws(socket: WebSocket[Any, Any, Any]) -> bool:
    """Owner-auth a WebSocket; on success return True and leave accepting to the caller.

    Guards can't be used here: they signal failure by raising, which on a WS rejects the
    handshake before the client can read why. So on failure we accept and send a 4401 close
    frame the browser's ``onclose`` can see, then return False for the caller to bail on.
    """
    try:
        verify_owner_auth(socket)
        return True
    except NotAuthorizedException:
        await socket.accept()
        await socket.close(code=4401, reason="Missing or invalid authorization")
        return False


def require_owner_or_guest_auth(connection: AnyConnection, _route_handler: BaseRouteHandler) -> None:
    if verify_guest_auth(connection) is None:
        verify_owner_auth(connection)


def require_app_auth(connection: AnyConnection, _route_handler: BaseRouteHandler) -> None:
    """Adapt verify_app_auth to be used as a route guard."""
    verify_app_auth(connection)


def require_service_caller_auth(connection: AnyConnection, _route_handler: BaseRouteHandler) -> None:
    """Adapt verify_service_caller_auth to be used as a route guard."""
    verify_service_caller_auth(connection)


def require_auto_suspend_auth(connection: AnyConnection, _route_handler: BaseRouteHandler) -> None:
    """Guard for the host that suspends this instance, which authenticates with the status token from config.toml.
    An instance without one isn't auto-suspended, so the route doesn't exist there."""
    expected = get_config().auto_suspend_status_token
    if expected is None:
        raise NotFoundException()
    token = _get_bearer_token_if_set(connection)
    if token is None or not hmac.compare_digest(token.encode(), expected.encode()):
        raise NotAuthorizedException(detail="auto-suspend status token required")


def require_owner_or_service_caller_auth(connection: AnyConnection, _route_handler: BaseRouteHandler) -> None:
    """Guard that passes if the caller is an owner (user/API key), an app or a scoped token."""
    try:
        verify_owner_auth(connection)
        return
    except NotAuthorizedException:
        pass
    verify_service_caller_auth(connection)


def build_login_url(zone: Domain, netloc: str, path: str, query: str) -> str:
    """Build an absolute ``/login?next=<original>`` URL on ``zone`` — the domain the
    request arrived on.

    Redirecting to the arriving domain (rather than always the canonical one) is what
    lets login happen on ``myhost.local`` when the user came in on ``myhost.local`` and
    on the public domain when they came in there — no forced bounce to a single domain.

    Caller passes URL parts so this works from either a Litestar ``Request`` or a raw ASGI
    scope.  The redirect target is absolute so it works from an app-subdomain request — a
    relative ``/login`` would otherwise resolve against the app's host, not the router's.
    """
    proto = zone.scheme
    # `request.url` always reports HTTP because Caddy terminated TLS before forwarding to
    # hypercorn — rebuild with the arriving domain's scheme.
    next_url = f"{proto}://{netloc}{path}"
    if query:
        next_url = f"{next_url}?{query}"
    return f"{proto}://{host_with_request_port(zone.name_no_port, netloc)}/login?next={quote(next_url, safe='')}"


def auth_required_response(request: Request[Any, Any, Any], exc: NotAuthorizedException) -> Response[Any]:
    """Response for an unauthenticated non-API HTTP request to a protected path.

    In general you should just raise a NotAuthorizedException and let litestar call this for you.

    NavigationConfirmationRequired gets the Continue page. Otherwise GET/HEAD redirect to /login with ?next= set to
    the requested URL, and other methods get a 401.
    """
    if isinstance(exc, NavigationConfirmationRequired):
        return confirm_navigation_response()
    if request.method not in ("GET", "HEAD"):
        return Response(content="Authentication required", status_code=401, media_type=MediaType.TEXT)
    zone = zone_for_request(request)
    return Redirect(path=build_login_url(zone, request.url.netloc, request.url.path, request.url.query))
