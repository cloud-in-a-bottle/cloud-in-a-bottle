"""Guest invites end to end: owner API, invite signup, login, and what the proxy lets a guest reach."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import AsyncIterator
from collections.abc import Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import bcrypt
import httpx
import pytest
import pytest_asyncio
from litestar import Litestar
from litestar.connection import ASGIConnection
from litestar.di import Provide
from litestar.exceptions import NotAuthorizedException
from litestar.plugins.jinja import JinjaTemplateEngine
from litestar.template.config import TemplateConfig

from compute_space.config import Config
from compute_space.config import provide_config
from compute_space.core.app_id import new_app_id
from compute_space.core.auth.auth import SESSION_COOKIE_NAME
from compute_space.core.auth.guests import redeem_invite
from compute_space.db import provide_db
from compute_space.tests._litestar_helpers import BROWSER_FETCH_METADATA
from compute_space.tests._litestar_helpers import auth_cookie
from compute_space.tests._litestar_helpers import make_http_scope
from compute_space.tests.conftest import _make_test_config
from compute_space.tests.conftest import open_db
from compute_space.web import app as web_app
from compute_space.web.app import _template_globals
from compute_space.web.auth.auth import verify_app_auth
from compute_space.web.middleware.subdomain_proxy import SubdomainProxyMiddleware
from compute_space.web.routes.api.invites import api_invites_routes
from compute_space.web.routes.api.settings import set_owner_username
from compute_space.web.routes.pages import login
from compute_space.web.routes.pages.apps import dashboard
from compute_space.web.routes.pages.invite import pages_invite_routes
from compute_space.web.routes.pages.login import pages_login_routes
from compute_space.web.routes.pages.settings import settings_page

ZONE = "host.example.com"
_JSON_ONLY = {"Accept": "application/json"}
ROUTER = f"https://{ZONE}"


class _Echo(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        names = ("X-OpenHost-Is-Owner", "X-OpenHost-User-Id", "X-OpenHost-Username")
        body = json.dumps({k: self.headers.get(k) for k in names}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def backend_ports() -> Iterator[list[int]]:
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _Echo) for _ in range(3)]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield [srv.server_address[1] for srv in servers]
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _seed_app(cfg: Config, name: str, port: int, public_paths: list[str], guest_paths: list[str]) -> str:
    app_id = new_app_id()
    with closing(open_db(cfg)) as db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, local_port, status, public_paths, guest_paths)"
            " VALUES (?, ?, '1', '/tmp/x', ?, 'running', ?, ?)",
            (app_id, name, port, json.dumps(public_paths), json.dumps(guest_paths)),
        )
        db.commit()
    return app_id


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return _make_test_config(tmp_path, zone_domain=ZONE, tls_enabled=True)


@pytest.fixture
def apps(cfg: Config, backend_ports: list[int]) -> dict[str, str]:
    shared, private, public = backend_ports
    return {
        # Guests get /view and the public /pub; /admin stays owner-only.
        "shared": _seed_app(cfg, "shared", shared, public_paths=["/pub"], guest_paths=["/view"]),
        "private": _seed_app(cfg, "private", private, public_paths=[], guest_paths=["/"]),
        # Fully public, and declares no guest_paths, so it can't be shared.
        "public": _seed_app(cfg, "public", public, public_paths=["/"], guest_paths=[]),
    }


@pytest_asyncio.fixture
async def client(cfg: Config, apps: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    web_dir = Path(web_app.__file__).parent
    litestar_app = Litestar(
        route_handlers=[
            api_invites_routes,
            pages_invite_routes,
            pages_login_routes,
            dashboard,
            settings_page,
            set_owner_username,
        ],
        template_config=TemplateConfig(directory=web_dir / "templates", engine=JinjaTemplateEngine),
        dependencies={"config": Provide(provide_config, sync_to_thread=False), "db": Provide(provide_db)},
        exception_handlers={NotAuthorizedException: web_app._auth_required_handler},
        openapi_config=None,
    )
    assert isinstance(litestar_app.template_engine, JinjaTemplateEngine)
    litestar_app.template_engine.engine.globals.update(_template_globals(cfg, web_dir / "static"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=SubdomainProxyMiddleware(litestar_app), client=("127.0.0.1", 1)),
        base_url=ROUTER,
        headers=BROWSER_FETCH_METADATA,
    ) as c:
        yield c


@pytest.fixture(autouse=True)
def _fast_bcrypt_and_fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    gensalt = bcrypt.gensalt
    monkeypatch.setattr(bcrypt, "gensalt", lambda: gensalt(4))
    monkeypatch.setattr(login, "_failed_logins", login.RateLimiter(limit=20, window_seconds=60))


_owner_cookies: dict[str, dict[str, str]] = {}


def _owner_cookie(cfg: Config) -> dict[str, str]:
    """The owner's session cookie, seeding the owner on first use."""
    if cfg.db_path not in _owner_cookies:
        _owner_cookies[cfg.db_path] = auth_cookie(cfg)
    return _owner_cookies[cfg.db_path]


async def _as_owner(cfg: Config, c: httpx.AsyncClient) -> None:
    c.cookies.clear()
    c.cookies.update(_owner_cookie(cfg))


async def _create_invite(c: httpx.AsyncClient, app_ids: list[str], expiry_hours: float = 1) -> tuple[int, str]:
    r = await c.post("/api/invites", json={"name": "for-alice", "app_ids": app_ids, "expiry_hours": expiry_hours})
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith(f"{ROUTER}/invite/")
    return r.json()["id"], r.json()["url"].removeprefix(ROUTER)


async def _sign_up(c: httpx.AsyncClient, path: str, username: str, password: str = "password1") -> httpx.Response:
    c.cookies.clear()
    return await c.post(path, data={"username": username, "password": password})


async def _invite_guest(cfg: Config, c: httpx.AsyncClient, app_ids: list[str], username: str) -> dict[str, str]:
    """Sign ``username`` up through a fresh invite to ``app_ids``, and return their cookies. Leaves the client
    signed in as them."""
    await _as_owner(cfg, c)
    _, path = await _create_invite(c, app_ids)
    assert (await _sign_up(c, path, username)).status_code == 302
    return dict(c.cookies)


async def _as(c: httpx.AsyncClient, cookies: dict[str, str]) -> None:
    c.cookies.clear()
    c.cookies.update(cookies)


async def _echo(c: httpx.AsyncClient, app: str, path: str = "/view") -> httpx.Response:
    return await c.get(f"https://{app}.{ZONE}{path}")


def _links(html: str) -> list[str]:
    """The app links on a guest's home page."""
    return re.findall(r'<li><a href="([^"]+)">', html)


def _seen(is_owner: str | None, user_id: object, username: str | None) -> dict[str, str | None]:
    uid = None if user_id is None else str(user_id)
    return {"X-OpenHost-Is-Owner": is_owner, "X-OpenHost-User-Id": uid, "X-OpenHost-Username": username}


def _user_id(cfg: Config, username: str) -> int:
    with closing(open_db(cfg)) as db:
        user_id: int = db.execute("SELECT user_id FROM users WHERE username = ?", (username,)).fetchone()[0]
        return user_id


@pytest.mark.asyncio
async def test_guest_reaches_only_shared_apps(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _as_owner(cfg, client)
    _, path = await _create_invite(client, [apps["shared"]])
    owner_id = _user_id(cfg, "owner")
    for p in ("/view", "/pub", "/admin"):
        assert (await _echo(client, "shared", p)).json() == _seen("true", owner_id, "owner")

    assert (await client.get(path)).status_code == 200
    r = await _sign_up(client, path, "alice")
    assert r.status_code == 302 and r.headers["location"] == "/"
    assert SESSION_COOKIE_NAME in client.cookies

    home = await client.get("/")
    assert home.status_code == 200 and "Hi, Alice" in home.text
    assert _links(home.text) == ["https://shared.host.example.com/view"]
    assert "private" not in home.text

    alice_id = _user_id(cfg, "alice")
    assert (await _echo(client, "shared")).json() == _seen(None, alice_id, "alice")
    # Public paths of a shared app identify the guest too.
    assert (await _echo(client, "shared", "/pub")).json() == _seen(None, alice_id, "alice")
    # Routes outside guest_paths stay owner-only: the guest is treated like a stranger (this app has public paths,
    # so that means a login redirect rather than a 404).
    assert (await _echo(client, "shared", "/admin")).status_code == 302
    assert (await _echo(client, "shared", "/view/../admin")).status_code == 302
    assert (await _echo(client, "private")).status_code == 404
    # A public app serves a guest it isn't shared with anonymously.
    assert (await _echo(client, "public")).json() == _seen(None, None, None)


@pytest.mark.asyncio
async def test_guest_gets_nothing_owner_only(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _invite_guest(cfg, client, [apps["shared"]], "alice")
    for method, url in (("GET", "/api/invites"), ("GET", "/api/guests"), ("DELETE", "/api/guests/1")):
        assert (await client.request(method, url, headers=_JSON_ONLY)).status_code == 401
    assert (await client.get("/settings")).status_code == 302


@pytest.mark.asyncio
async def test_guest_cookie_is_not_app_auth(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    """An app's browser code running for a guest must not get to call services as that app."""
    await _invite_guest(cfg, client, [apps["shared"]], "alice")
    cookie = f"{SESSION_COOKIE_NAME}={client.cookies[SESSION_COOKIE_NAME]}"
    scope = make_http_scope("GET", "/x", host=ZONE, cookie=cookie, headers={"Origin": f"https://shared.{ZONE}"})
    with pytest.raises(NotAuthorizedException):
        verify_app_auth(ASGIConnection(scope))


@pytest.mark.asyncio
async def test_invite_works_once(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _as_owner(cfg, client)
    _, once = await _create_invite(client, [apps["shared"]])
    deleted_id, deleted = await _create_invite(client, [apps["shared"]])
    assert (await client.delete(f"/api/invites/{deleted_id}")).status_code == 204
    expired_id, expired = await _create_invite(client, [apps["shared"]])
    with closing(open_db(cfg)) as db:
        db.execute("UPDATE invites SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (expired_id,))
        db.commit()
    listed = (await client.get("/api/invites")).json()
    assert [(i["apps"], i["expired"]) for i in listed] == [(["shared"], True), (["shared"], False)]

    assert (await _sign_up(client, once, "alice")).status_code == 302
    for path in (once, deleted, expired, "/invite/not-a-token"):
        assert (await _sign_up(client, path, "bob")).status_code == 404
        r = await client.get(path)
        assert r.status_code == 404 and "Invite closed" in r.text

    # The used invite is gone; the guest it made stays.
    await _as_owner(cfg, client)
    assert [i["id"] for i in (await client.get("/api/invites")).json()] == [expired_id]
    guests = (await client.get("/api/guests")).json()
    assert [(g["username"], g["apps"]) for g in guests] == [("alice", ["shared"])]


@pytest.mark.asyncio
async def test_signup_validation(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _as_owner(cfg, client)
    _, path = await _create_invite(client, [apps["shared"]])
    assert "taken" in (await _sign_up(client, path, "owner")).text
    assert "at least 8" in (await _sign_up(client, path, "alice", password="short")).text
    assert "Username must" in (await _sign_up(client, path, "Not Valid")).text
    # Failed attempts leave the invite usable.
    assert (await _sign_up(client, path, "alice")).status_code == 302


@pytest.mark.asyncio
async def test_taken_username_at_redemption_keeps_the_invite(
    cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]
) -> None:
    """A username that becomes taken between the form's check and the insert rolls the invite's deletion back."""
    await _as_owner(cfg, client)
    _, path = await _create_invite(client, [apps["shared"]])
    with closing(open_db(cfg)) as db:
        with pytest.raises(sqlite3.IntegrityError):
            redeem_invite(db, path.removeprefix("/invite/"), "owner", "x")
        db.rollback()
        assert db.execute("SELECT COUNT(*) FROM invites").fetchone()[0] == 1
    assert (await _sign_up(client, path, "alice")).status_code == 302


@pytest.mark.asyncio
async def test_owner_cannot_take_a_guests_username(
    cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]
) -> None:
    await _invite_guest(cfg, client, [apps["shared"]], "alice")
    await _as_owner(cfg, client)
    r = await client.post("/api/settings/owner_username", json={"username": "alice"})
    assert r.status_code == 400 and "taken" in r.text


@pytest.mark.asyncio
async def test_create_invite_validation(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _as_owner(cfg, client)
    for body in (
        {"app_ids": []},
        {"app_ids": ["nope"]},
        {"app_ids": [apps["public"]]},
        {"app_ids": [apps["shared"]], "expiry_hours": 0},
        {"app_ids": [apps["shared"]], "expiry_hours": 1e12},
    ):
        r = await client.post("/api/invites", json={"name": "x", "expiry_hours": 1, **body})
        assert r.status_code == 400, body


@pytest.mark.asyncio
async def test_deleting_a_guest_revokes_access(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    alice = await _invite_guest(cfg, client, [apps["shared"]], "alice")
    bob = await _invite_guest(cfg, client, [apps["shared"]], "bob")

    # Deleting an unused invite leaves the guests alone.
    await _as_owner(cfg, client)
    unused_id, _ = await _create_invite(client, [apps["shared"]])
    assert (await client.delete(f"/api/invites/{unused_id}")).status_code == 204
    await _as(client, alice)
    assert (await _echo(client, "shared")).status_code == 200

    await _as_owner(cfg, client)
    assert (await client.delete(f"/api/guests/{_user_id(cfg, 'bob')}")).status_code == 204
    # The owner can't be deleted as a guest.
    assert (await client.delete(f"/api/guests/{_user_id(cfg, 'owner')}")).status_code == 204
    await _as(client, bob)
    assert (await _echo(client, "shared")).status_code == 302
    await _as(client, alice)
    assert (await _echo(client, "shared")).status_code == 200
    with closing(open_db(cfg)) as db:
        assert [r[0] for r in db.execute("SELECT username FROM users ORDER BY username")] == ["alice", "owner"]
        assert db.execute("SELECT COUNT(*) FROM guest_apps").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_invite_skips_a_removed_app(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _as_owner(cfg, client)
    _, path = await _create_invite(client, [apps["shared"], apps["private"]])
    with closing(open_db(cfg)) as db:
        db.execute("DELETE FROM apps WHERE name = 'private'")
        db.commit()
    assert (await client.get("/api/invites")).json()[0]["apps"] == ["shared"]
    assert (await _sign_up(client, path, "alice")).status_code == 302
    await _as_owner(cfg, client)
    assert (await client.get("/api/guests")).json()[0]["apps"] == ["shared"]


@pytest.mark.asyncio
async def test_owner_logs_in_with_a_password_only(
    cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]
) -> None:
    _owner_cookie(cfg)
    page = (await client.get("/login")).text
    assert "<h2>Log in</h2>" in page and 'name="username"' not in page and "another user" not in page
    assert "Invalid password" in (await client.post("/login", data={"password": "wrong"})).text
    # A username from an older client is ignored: the password form is the owner's.
    r = await client.post("/login", data={"username": "admin", "password": "testpass1"})
    assert r.status_code == 302
    assert "Hi," not in (await client.get("/")).text


@pytest.mark.asyncio
async def test_guest_logs_in_with_a_username(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    await _invite_guest(cfg, client, [apps["shared"]], "alice")
    client.cookies.clear()

    page = (await client.get("/login?next=/x")).text
    assert "<h2>Owner login</h2>" in page and 'name="username"' not in page
    assert 'Not the owner? <a href="/login?as=guest&amp;next=/x">Log in as another user</a>' in page
    page = (await client.get("/login?as=guest")).text
    assert "<h2>Guest login</h2>" in page and 'name="username"' in page and 'name="as" value="guest"' in page

    # The owner's password form never signs a guest in, even with the guest's password.
    r = await client.post("/login", data={"password": "password1"})
    assert r.status_code == 200 and "Invalid password" in r.text
    r = await client.post("/login", data={"as": "guest", "username": "", "password": "password1"})
    assert r.status_code == 200 and "Enter your username" in r.text
    r = await client.post("/login", data={"as": "guest", "username": "alice", "password": "nope"})
    assert "Invalid username or password" in r.text and 'name="username"' in r.text and 'value="alice"' in r.text

    r = await client.post("/login", data={"as": "guest", "username": "alice", "password": "password1"})
    assert r.status_code == 302
    assert "Hi, Alice" in (await client.get("/")).text
    assert (await client.post("/logout")).status_code == 302
    assert (await client.get("/")).status_code == 302


@pytest.mark.asyncio
async def test_failed_logins_are_rate_limited(cfg: Config, client: httpx.AsyncClient) -> None:
    _owner_cookie(cfg)
    for _ in range(20):
        assert "Invalid" in (await client.post("/login", data={"password": "wrong"})).text
    r = await client.post("/login", data={"password": "testpass1"})
    assert "Too many attempts" in r.text and SESSION_COOKIE_NAME not in r.cookies


def test_single_owner_is_enforced(cfg: Config) -> None:
    _owner_cookie(cfg)
    with closing(open_db(cfg)) as db:
        db.execute("INSERT INTO users (username, password_hash, role) VALUES ('guest1', 'x', 'guest')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO users (username, password_hash) VALUES ('second', 'x')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO users (username, password_hash, role) VALUES ('third', 'x', 'admin')")


@pytest.mark.asyncio
async def test_share_apps_on_the_app_page(cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]) -> None:
    alice = await _invite_guest(cfg, client, [apps["shared"]], "alice")
    alice_id = _user_id(cfg, "alice")
    owner = _owner_cookie(cfg)

    async def share(app: str, user_ids: list[int]) -> httpx.Response:
        await _as(client, owner)
        return await client.put(f"/api/apps/{apps[app]}/guests", json={"user_ids": user_ids})

    assert (await _echo(client, "private")).status_code == 404

    r = await share("private", [alice_id])
    assert r.status_code == 200
    assert [(g["username"], g["assigned"]) for g in r.json()] == [("alice", True)]
    await _as(client, alice)
    assert (await _echo(client, "private")).json() == _seen(None, alice_id, "alice")
    home = (await client.get("/")).text
    assert _links(home) == ["https://private.host.example.com/", "https://shared.host.example.com/view"]

    # What the invite shared can be unshared here too.
    assert (await share("shared", [])).json() == [{"user_id": alice_id, "username": "alice", "assigned": False}]
    await _as(client, alice)
    assert (await _echo(client, "shared")).status_code == 302
    assert (await _echo(client, "private")).status_code == 200

    assert (await share("private", [_user_id(cfg, "owner")])).status_code == 400
    assert (await share("private", [10**6])).status_code == 400
    assert (await share("public", [alice_id])).status_code == 400
    await _as(client, owner)
    assert (await client.put("/api/apps/nope/guests", json={"user_ids": []})).status_code == 404
    await _as(client, alice)
    r = await client.put(f"/api/apps/{apps['private']}/guests", json={"user_ids": [alice_id]}, headers=_JSON_ONLY)
    assert r.status_code == 401

    # Deleting the guest drops what was shared with them.
    await _as(client, owner)
    assert (await client.delete(f"/api/guests/{alice_id}")).status_code == 204
    with closing(open_db(cfg)) as db:
        assert db.execute("SELECT COUNT(*) FROM guest_apps").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_home_skips_an_app_that_dropped_its_guest_paths(
    cfg: Config, client: httpx.AsyncClient, apps: dict[str, str]
) -> None:
    await _invite_guest(cfg, client, [apps["shared"], apps["private"]], "alice")
    with closing(open_db(cfg)) as db:
        db.execute("UPDATE apps SET guest_paths = '[]' WHERE name = 'private'")
        db.commit()
    home = await client.get("/")
    assert home.status_code == 200 and _links(home.text) == ["https://shared.host.example.com/view"]
    assert (await _echo(client, "private")).status_code == 404


@pytest.mark.asyncio
async def test_narrow_pages_follow_the_owners_theme(cfg: Config, client: httpx.AsyncClient) -> None:
    with closing(open_db(cfg)) as db:
        db.execute("INSERT INTO settings (key, value) VALUES ('theme', '{\"style\": \"dark\"}')")
        db.commit()
    page = (await client.get("/login")).text
    assert '<html lang="en" data-style="dark">' in page and "themes.css" in page
