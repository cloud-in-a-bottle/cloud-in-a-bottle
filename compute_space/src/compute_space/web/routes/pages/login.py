import asyncio
import sqlite3
from typing import Any
from urllib.parse import urlparse

from litestar import Request
from litestar import Response
from litestar import Router
from litestar import get
from litestar import post
from litestar.di import NamedDependency
from litestar.exceptions import NotAuthorizedException
from litestar.response import Redirect
from litestar.response import Template

from compute_space.core.auth.auth import SESSION_COOKIE_NAME
from compute_space.core.auth.auth import create_password_session
from compute_space.core.auth.auth import revoke_session
from compute_space.core.auth.rate_limit import RateLimiter
from compute_space.core.domains import Domain
from compute_space.web.auth.auth import require_owner_or_guest_auth
from compute_space.web.auth.auth import verify_owner_auth
from compute_space.web.auth.cookies import build_session_cookie
from compute_space.web.auth.cookies import clear_session_cookie
from compute_space.web.helpers.zone import zone_for_request
from compute_space.web.middleware.subdomain_proxy import resolve_forwarded_for

# Failed sign-ins per client IP. Generous enough for a room of people behind one NAT making typos.
_failed_logins = RateLimiter(limit=20, window_seconds=60)


def _validated_next(next_url: str, db: sqlite3.Connection) -> str | None:
    """Return ``next_url`` if it's a safe post-login redirect target, else None.

    Accepts either a path-relative URL or an absolute URL under any configured domain
    (router or app subdomain).  Anything else is rejected so a hostile ``?next=`` can't
    bounce the operator off to a phishing page.
    """
    if not next_url:
        return None
    parsed = urlparse(next_url)
    if not parsed.scheme and not parsed.netloc:
        return next_url
    if parsed.hostname is not None and Domain.match(db, parsed.hostname) is not None:
        return next_url
    return None


def _has_guests(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM users WHERE role = 'guest'").fetchone() is not None


def _login_page(db: sqlite3.Connection, next_url: str, as_guest: bool, **context: str) -> Template:
    """The owner's password-only form, or with ``as_guest`` a guest's username and password form."""
    return Template(
        template_name="login.html",
        context={"next": next_url, "as_guest": as_guest, "has_guests": _has_guests(db), **context},
    )


@get("/login")
async def login_get(
    request: Request[Any, Any, Any],
    db: NamedDependency[sqlite3.Connection],
) -> Response[Any]:
    next_param = request.query_params.get("next", "")
    try:
        verify_owner_auth(request)
        return Redirect(path=_validated_next(next_param, db) or "/")
    except NotAuthorizedException:
        return _login_page(db, next_param, as_guest=request.query_params.get("as") == "guest")


@post("/login", status_code=200)
async def login_post(
    request: Request[Any, Any, Any],
    db: NamedDependency[sqlite3.Connection],
) -> Response[Any]:
    form = await request.form()
    as_guest = form.get("as") == "guest"
    username = form.get("username", "").strip() if as_guest else ""
    password = form.get("password")
    next_url = form.get("next", "")
    client = resolve_forwarded_for(request) or ""
    if _failed_logins.is_limited(client):
        return _login_page(db, next_url, as_guest, username=username, error="Too many attempts, try again later")
    if as_guest and not username:
        return _login_page(db, next_url, as_guest, error="Enter your username")
    if not isinstance(password, str) or not (
        session_token := await asyncio.to_thread(create_password_session, username or None, password)
    ):
        _failed_logins.hit(client)
        error = "Invalid username or password" if as_guest else "Invalid password"
        return _login_page(db, next_url, as_guest, username=username, error=error)

    dest = _validated_next(next_url, db) or "/"
    response = Redirect(path=dest)
    # Scope the cookie to the domain the login arrived on (covers its `*.domain` app
    # subdomains too), so a login on `.local` stays on `.local` and one on the public
    # domain stays there — rather than always the canonical zone.
    response.set_cookie(build_session_cookie(session_token, zone_for_request(request)))
    return response


@post("/logout", status_code=200, guards=[require_owner_or_guest_auth])
async def logout(
    request: Request[Any, Any, Any],
    db: NamedDependency[sqlite3.Connection],
) -> Response[Any]:
    if session_token := request.cookies.get(SESSION_COOKIE_NAME):
        revoke_session(session_token, db)
        db.commit()

    response: Response[Any] = Redirect(path="/login")
    response.set_cookie(clear_session_cookie(zone_for_request(request)))
    return response


pages_login_routes = Router(path="/", route_handlers=[login_get, login_post, logout])
