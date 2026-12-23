"""Two real routers, with one linked to the other's services."""

import hashlib
import json
import socket
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import attr
import pytest
import requests

from compute_space.tests.local_stack import LocalStack
from compute_space.tests.local_stack import complete_setup
from compute_space.tests.local_stack import make_local_stack_config
from compute_space.tests.utils import managed_router

HEALTH = "github.com/org/health"
SECRETS = "github.com/org/secrets"
HEALTH_APP = "HeathApp1111"
SECRETS_APP = "SecretsApp11"
CONSUMER_APP = "ConsumerAp11"
CONSUMER_TOKEN = "consumer-token"


class _Provider(BaseHTTPRequestHandler):
    """Answers with what it received, or misbehaves in the way the path asks for."""

    protocol_version = "HTTP/1.1"

    def _answer(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in {"Content-Length": str(len(body)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _handle(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path = urlsplit(self.path).path
        if path == "/api/redirect":
            self._answer(302, b"", {"Location": "http://127.0.0.1:1/internal"})
        elif path == "/api/hostile-headers":
            self._answer(
                200, b"<script>", {"Content-Type": "text/html", "Set-Cookie": "session_token=x", "X-Evil": "1"}
            )
        elif path in ("/api/evil-grant-url", "/api/own-grant-url"):
            url = "https://evil.example/" if "evil" in path else f"http://health.{self.headers['X-Forwarded-Host']}/"
            url = self.headers.get("If-None-Match") or url
            grant = {"grant": "folder", "scope": "app", "grant_url": url}
            self._answer(403, json.dumps({"error": "permission_required", "required_grant": grant}).encode(), {})
        elif path == "/api/large":
            self._answer(200, b"x" * 2_000_000, {"Content-Type": "application/octet-stream"})
        else:
            seen = {"path": self.path, "body": body.decode(), "headers": dict(self.headers.items())}
            self._answer(200, json.dumps(seen).encode(), {"Content-Type": "application/json", "ETag": "abc"})

    do_GET = do_POST = _handle

    def log_message(self, format: str, *args: Any) -> None:
        pass


@attr.s(auto_attribs=True, frozen=True)
class Instance:
    stack: LocalStack
    owner: requests.Session

    @property
    def url(self) -> str:
        return self.stack.router_url

    def sql(self, query: str, *params: Any) -> list[Any]:
        with closing(sqlite3.connect(self.stack.config.db_path)) as db, db:
            return db.execute(query, params).fetchall()

    def add_app(self, app_id: str, name: str, provides: str | None = None) -> None:
        self.sql(
            "INSERT INTO apps (app_id, name, version, repo_path, local_port, status)"
            " VALUES (?, ?, '1.0', '/tmp/none', ?, 'running')",
            app_id,
            name,
            _start_provider(),
        )
        if provides:
            self.sql("INSERT INTO service_providers_v2 VALUES (?, ?, '1.2.0', '/api')", provides, app_id)

    def owner_api(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        return self.owner.request(method, self.url + path, timeout=20, **kwargs)

    def create_token(self, **body: Any) -> str:
        response = self.owner_api("POST", "/api/scoped-tokens", json=body)
        assert response.status_code == 200, response.text
        token: str = response.json()["token"]
        return token


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_provider() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


@pytest.fixture(scope="module")
def instances(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Instance, Instance]]:
    """(private, public): a consumer app on one, health and secrets providers on the other."""
    configs = [
        make_local_stack_config(
            data_root_dir=str(tmp_path_factory.mktemp(name)), port=_unused_port(), zone_name=name, default_apps=[]
        )
        for name in ("private", "public")
    ]
    with managed_router(configs[0]), managed_router(configs[1]):
        private, public = (Instance(stack, complete_setup(stack)) for stack in (LocalStack(config=c) for c in configs))
        public.add_app(HEALTH_APP, "apple-health", HEALTH)
        public.add_app(SECRETS_APP, "secrets", SECRETS)
        private.add_app(CONSUMER_APP, "soreness-tracker")
        private.sql(
            "INSERT INTO app_tokens VALUES (?, ?)", CONSUMER_APP, hashlib.sha256(CONSUMER_TOKEN.encode()).hexdigest()
        )
        yield private, public


@pytest.fixture
def private(instances: tuple[Instance, Instance]) -> Instance:
    instance = instances[0]
    for table in ("linked_instances", "permissions_v2", "service_providers_v2"):
        instance.sql(f"DELETE FROM {table}")
    instance.sql("DELETE FROM linked_providers")
    return instance


@pytest.fixture
def public(instances: tuple[Instance, Instance]) -> Instance:
    instance = instances[1]
    instance.sql("DELETE FROM token_permissions")
    instance.sql("DELETE FROM token_services")
    instance.sql("DELETE FROM scoped_tokens")
    return instance


def _link(private: Instance, public: Instance, token: str, enable: bool = True) -> dict[str, Any]:
    response = private.owner_api("POST", "/api/links", json={"name": "public", "url": public.url, "token": token})
    assert response.status_code == 200, response.text
    link: dict[str, Any] = response.json()
    if enable:
        choices = [{"service_url": p["service_url"], "app_id": p["app_id"]} for p in link["providers"]]
        response = private.owner_api("PUT", f"/api/links/{link['link_id']}/providers", json={"enabled": choices})
        assert response.status_code == 200, response.text
    return link


@pytest.fixture
def health_token(public: Instance) -> str:
    return public.create_token(name="private-link", services=[{"service_url": HEALTH, "grants": ["read"]}])


@pytest.fixture
def link(private: Instance, public: Instance, health_token: str) -> dict[str, Any]:
    return _link(private, public, health_token)


def _call(
    private: Instance, path: str = "/v1/metrics", method: str = "GET", service: str = HEALTH, **kwargs: Any
) -> requests.Response:
    headers = {
        "X-OpenHost-Authorization": f"Bearer {CONSUMER_TOKEN}",
        "X-OpenHost-Service": service,
        **kwargs.pop("headers", {}),
    }
    url = f"{private.url}/api/services/v2/call-by-url{path}"
    return requests.request(method, url, headers=headers, timeout=20, allow_redirects=False, **kwargs)


def _grant(private: Instance, grant: Any = "read") -> None:
    body = {"app_id": CONSUMER_APP, "service_url": HEALTH, "grant": grant}
    assert private.owner_api("POST", "/api/permissions/v2/grant_global_scoped", json=body).status_code == 200


def test_an_app_calls_a_service_on_the_linked_instance(private: Instance, link: dict[str, Any]) -> None:
    _grant(private)
    response = _call(
        private,
        "/v1/time%20series?metric=a%26b",
        "POST",
        data="hello",
        headers={"Cookie": "a=b", "Origin": "http://soreness-tracker.x", "Referer": "http://x/", "X-Custom": "1"},
    )
    assert response.status_code == 200, response.text
    seen = response.json()
    assert (seen["path"], seen["body"]) == ("/api/v1/time%20series?metric=a%26b", "hello")
    received = {k.lower(): v for k, v in seen["headers"].items()}
    assert received["x-openhost-consumer-name"] == "token:private-link"
    assert json.loads(received["x-openhost-permissions"]) == [{"grant": "read", "scope": "global"}]
    for leaked in ("cookie", "origin", "referer", "x-custom", "x-openhost-authorization", "authorization"):
        assert leaked not in received
    assert "private.localhost" not in json.dumps(seen) and "soreness" not in json.dumps(seen)
    assert response.headers["etag"] == "abc"


def test_an_app_must_hold_the_tokens_grants(private: Instance, link: dict[str, Any]) -> None:
    response = _call(private)
    assert response.status_code == 403
    required = response.json()["required_grant"]
    assert (required["grant"], required["scope"]) == ("read", "app")
    assert urlsplit(required["grant_url"]).netloc == urlsplit(private.url).netloc

    page = private.owner.get(required["grant_url"], timeout=20)
    assert page.status_code == 200 and "linked instance public" in page.text
    query = {k: v[0] for k, v in parse_qs(urlsplit(required["grant_url"]).query).items()}
    body = {"app_id": query["app"], "service_url": query["service"], "grant": json.loads(query["grant"])}
    approve = {**body, "provider_app_id": query["linked_provider"]}
    assert private.owner_api("POST", "/api/permissions/v2/grant_linked", json=approve).status_code == 200
    assert _call(private).status_code == 200

    # The approval is for the linked provider only, and goes away with the link.
    assert private.sql("SELECT scope FROM permissions_v2") == [("app",)]
    assert private.owner_api("DELETE", f"/api/links/{link['link_id']}").status_code == 204
    assert private.sql("SELECT * FROM permissions_v2") == []
    assert _call(private).status_code == 503


def test_nothing_is_usable_until_the_owner_enables_it(private: Instance, public: Instance, health_token: str) -> None:
    _link(private, public, health_token, enable=False)
    _grant(private)
    assert _call(private).status_code == 503
    providers = private.owner_api("GET", f"/api/services/v2/providers?service={HEALTH}").json()["providers"]
    assert providers == []


def test_a_new_service_on_the_other_instance_stays_disabled(
    private: Instance, public: Instance, link: dict[str, Any]
) -> None:
    token_id = public.sql("SELECT token_id FROM scoped_tokens")[0][0]
    public.sql("INSERT INTO token_services VALUES (?, ?)", token_id, SECRETS)
    refreshed = private.owner_api("POST", f"/api/links/{link['link_id']}/refresh").json()
    assert {p["service_url"]: p["enabled"] for p in refreshed["providers"]} == {HEALTH: True, SECRETS: False}
    assert _call(private, service=SECRETS).status_code == 503


def test_apps_discover_linked_providers_and_can_name_them(private: Instance, link: dict[str, Any]) -> None:
    _grant(private)
    auth = {"X-OpenHost-Authorization": f"Bearer {CONSUMER_TOKEN}"}
    url = f"{private.url}/api/services/v2/providers"
    [provider] = requests.get(url, params={"service": HEALTH}, headers=auth, timeout=20).json()["providers"]
    assert provider["app_id"] == f"{link['link_id']}:{HEALTH_APP}"
    assert (provider["status"], provider["linked_instance"], provider["is_default"]) == ("running", "public", True)
    assert _call(private, headers={"X-OpenHost-Provider": provider["app_id"]}).status_code == 200


def test_a_local_provider_wins(private: Instance, link: dict[str, Any]) -> None:
    private.sql("INSERT INTO service_providers_v2 VALUES (?, ?, '1.0.0', '/local')", HEALTH, CONSUMER_APP)
    assert _call(private).json()["path"] == "/local/v1/metrics"
    # A local provider that is down doesn't send the call elsewhere.
    private.sql("UPDATE apps SET status = 'stopped'")
    try:
        assert _call(private).status_code == 503
    finally:
        private.sql("UPDATE apps SET status = 'running'")


def test_responses_from_the_linked_instance_are_untrusted(private: Instance, link: dict[str, Any]) -> None:
    _grant(private)
    redirect = _call(private, "/redirect")
    assert redirect.status_code == 502 and "location" not in redirect.headers
    hostile = _call(private, "/hostile-headers")
    assert hostile.status_code == 200
    assert "set-cookie" not in hostile.headers and "x-evil" not in hostile.headers
    assert hostile.headers["content-security-policy"] == "sandbox"
    assert "grant_url" not in _call(private, "/evil-grant-url").json()["required_grant"]
    assert len(_call(private, "/large").content) == 2_000_000


def test_a_grant_page_on_the_linked_instance_is_kept(
    private: Instance, public: Instance, link: dict[str, Any]
) -> None:
    _grant(private)
    grant_url = public.stack.app_url("apple-health") + "/grant"
    response = _call(private, "/own-grant-url", headers={"If-None-Match": grant_url})
    assert response.json()["required_grant"]["grant_url"] == grant_url


@pytest.mark.parametrize("path", ["/%2e%2e/%2e%2e/tokens", "/..%2f..%2ftokens", "/%252e%252e/x"])
def test_a_call_cannot_leave_the_service(private: Instance, link: dict[str, Any], path: str) -> None:
    _grant(private)
    assert _call(private, path).status_code in (400, 404)


def test_revoking_the_token_ends_access(private: Instance, public: Instance, link: dict[str, Any]) -> None:
    _grant(private)
    public.sql("DELETE FROM scoped_tokens")
    assert _call(private).status_code != 200
    private.sql("UPDATE linked_instances SET refreshed_at = NULL")
    response = _call(private)
    assert response.status_code == 503 and "didn't accept the token" in response.text


@pytest.mark.parametrize("url", ["http://example.com", "https://example.com/path", "ftp://x", "", "https://a@b.com"])
def test_bad_addresses_are_refused(private: Instance, url: str) -> None:
    response = private.owner_api("POST", "/api/links", json={"name": "x", "url": url, "token": "t"})
    assert response.status_code == 400
    assert private.sql("SELECT * FROM linked_instances") == []


def test_a_link_needs_a_scoped_token(private: Instance, public: Instance) -> None:
    full = public.owner_api("POST", "/api/tokens", json={"name": "t", "expiry_hours": "never"}).json()["token"]
    response = private.owner_api("POST", "/api/links", json={"name": "x", "url": public.url, "token": full})
    assert response.status_code == 400
    assert private.sql("SELECT * FROM linked_instances") == []


def test_the_token_is_never_shown_again(private: Instance, link: dict[str, Any], health_token: str) -> None:
    assert health_token not in private.owner_api("GET", "/api/links").text
    assert health_token not in private.owner_api("GET", "/settings").text


def test_a_scoped_token_cannot_reach_through_a_link(private: Instance, link: dict[str, Any]) -> None:
    token = private.create_token(name="outsider", services=[{"service_url": HEALTH, "grants": ["read"]}])
    auth = {"X-OpenHost-Authorization": f"Bearer {token}"}
    assert _call(private, headers=auth).status_code == 503
    named = {**auth, "X-OpenHost-Provider": f"{link['link_id']}:{HEALTH_APP}"}
    assert _call(private, headers=named).status_code == 503
    access = requests.get(f"{private.url}/api/services/v2/access", headers=auth, timeout=20).json()
    assert access["services"][0]["providers"] == []


def test_a_token_can_open_only_the_apps_it_was_given(public: Instance) -> None:
    token = public.create_token(name="opener", app_ids=[HEALTH_APP])
    auth = {"X-OpenHost-Authorization": f"Bearer {token}"}
    opened = requests.get(public.stack.app_url("apple-health") + "/any", headers=auth, timeout=20)
    received = {k.lower(): v for k, v in opened.json()["headers"].items()}
    assert received["x-openhost-is-owner"] == "true"
    assert "x-openhost-authorization" not in received
    assert requests.get(public.stack.app_url("secrets") + "/any", headers=auth, timeout=20).status_code == 404
    dashboard_api = requests.get(f"{public.url}/api/apps", headers=auth, timeout=20, allow_redirects=False)
    assert dashboard_api.status_code == 302 and "/login" in dashboard_api.headers["location"]


def test_an_app_can_open_another_only_once_granted(private: Instance) -> None:
    private.sql("DELETE FROM apps WHERE name = 'notes'")
    private.add_app("NotesApp1111", "notes")
    auth = {"X-OpenHost-Authorization": f"Bearer {CONSUMER_TOKEN}"}
    url = private.stack.app_url("notes") + "/any"
    assert requests.get(url, headers=auth, timeout=20).status_code == 404
    grant = {"capability": "access_app", "app_id": "NotesApp1111"}
    params = {"app": CONSUMER_APP, "service": "github.com/cloud-in-a-bottle/cloud-in-a-bottle/services/platform"}
    page = private.owner_api("GET", "/approve-permissions-v2", params={**params, "grant": json.dumps(grant)})
    assert "This lets soreness-tracker use the app notes as if it were you" in page.text
    body = {"app_id": CONSUMER_APP, "service_url": params["service"], "grant": grant}
    assert private.owner_api("POST", "/api/permissions/v2/grant_global_scoped", json=body).status_code == 200
    assert requests.get(url, headers=auth, timeout=20).status_code == 200
