import hashlib
import json
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.exceptions import WebSocketDisconnect
from litestar.response.base import ASGIResponse
from litestar.testing import TestClient

from compute_space.config import Config
from compute_space.config import provide_config
from compute_space.core.auth.auth import is_openhost_credential
from compute_space.core.auth.permissions_v2 import grant_permission_v2
from compute_space.core.auth.platform_grants import PLATFORM_SERVICE_URL
from compute_space.core.auth.platform_grants import access_app_grant
from compute_space.core.auth.scoped_tokens import create_scoped_token
from compute_space.db import provide_db
from compute_space.tests.conftest import _make_test_config
from compute_space.tests.conftest import open_db
from compute_space.tests.test_provider_selection import CONSUMER_APP_ID
from compute_space.tests.test_provider_selection import CONSUMER_TOKEN
from compute_space.tests.test_provider_selection import SVC_DATA
from compute_space.tests.test_provider_selection import _seed_consumer
from compute_space.tests.test_provider_selection import _seed_providers
from compute_space.web.routes.api.permissions_v2 import api_permissions_v2_routes
from compute_space.web.routes.api.scoped_tokens import api_scoped_tokens_routes
from compute_space.web.routes.api.services_v2 import api_services_v2_routes
from compute_space.web.routes.api.system import system_routes
from compute_space.web.routes.services_v2 import services_v2_routes

SVC_OTHER = "github.com/org/repo/services/other"
BY_URL = "/api/services/v2/call-by-url/items"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    cfg = _make_test_config(tmp_path, port=20600)
    _seed_consumer(cfg.db_path)
    _seed_providers(cfg.db_path)
    with closing(open_db(cfg)) as db, db:
        db.execute("INSERT INTO api_tokens (name, token_hash, expires_at) VALUES ('full', ?, '')", (_hash("full"),))
        db.execute(
            "INSERT INTO service_providers_v2 (service_url, app_id, service_version, endpoint)"
            " SELECT ?, app_id, '1.0.0', '/' FROM apps WHERE name = 'data-provider-a'",
            (SVC_OTHER,),
        )
    return cfg


@pytest.fixture
def proxied(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    proxy = AsyncMock(return_value=ASGIResponse(body=b"{}", media_type="application/json"))
    monkeypatch.setattr("compute_space.web.routes.services_v2.proxy_http_request", proxy)
    return proxy


@pytest.fixture
def client(cfg: Config, proxied: AsyncMock) -> Iterator[TestClient[Litestar]]:
    app = Litestar(
        route_handlers=[
            services_v2_routes,
            api_services_v2_routes,
            api_scoped_tokens_routes,
            api_permissions_v2_routes,
            system_routes,
        ],
        dependencies={"config": Provide(provide_config, sync_to_thread=False), "db": Provide(provide_db)},
        openapi_config=None,
    )
    with TestClient(app=app) as c:
        yield c


def _auth(token: str) -> dict[str, str]:
    return {"X-OpenHost-Authorization": f"Bearer {token}"}


def _create(client: TestClient[Litestar], **overrides: Any) -> tuple[str, str]:
    body = {"name": "agent", "services": [{"service_url": SVC_DATA, "grants": ["read", {"key": "K"}]}], **overrides}
    response = client.post("/api/scoped-tokens", json=body, headers=_auth("full"))
    assert response.status_code == 200, response.text
    return response.json()["token_id"], response.json()["token"]


def _call(client: TestClient[Litestar], token: str, service: str = SVC_DATA, **headers: str) -> Any:
    return client.get(BY_URL, headers={**_auth(token), "X-OpenHost-Service": service, **headers})


def test_a_scoped_token_calls_a_service_with_its_own_name_and_grants(
    client: TestClient[Litestar], proxied: AsyncMock
) -> None:
    token_id, token = _create(client)
    assert _call(client, token).status_code == 200
    sent = dict(proxied.await_args.kwargs["extra_headers"])
    assert sent["X-OpenHost-Consumer-Id"] == token_id
    # App names can't contain a colon, so a provider can't mistake a token for an app.
    assert sent["X-OpenHost-Consumer-Name"] == "token:agent"
    granted = json.loads(sent["X-OpenHost-Permissions"])
    assert [g["scope"] for g in granted] == ["global", "global"]
    assert {json.dumps(g["grant"]) for g in granted} == {'"read"', '{"key": "K"}'}


def test_a_scoped_token_cannot_call_other_services(client: TestClient[Litestar], proxied: AsyncMock) -> None:
    _, token = _create(client)
    response = _call(client, token, SVC_OTHER)
    assert response.status_code == 403
    assert response.json()["extra"]["code"] == "service_not_allowed"
    proxied.assert_not_awaited()
    with (
        pytest.raises(WebSocketDisconnect) as exc,
        client.websocket_connect(BY_URL, headers={**_auth(token), "X-OpenHost-Service": SVC_OTHER}) as socket,
    ):
        socket.receive_text()
    assert exc.value.code == 4403


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/tokens"),
        ("POST", "/api/tokens"),
        ("GET", "/api/scoped-tokens"),
        ("POST", "/api/scoped-tokens"),
        ("GET", "/api/permissions/v2"),
        ("POST", "/api/permissions/v2/grant_global_scoped"),
        ("POST", "/api/permissions/v2/grant_app_scoped"),
        ("POST", "/api/permissions/v2/grant_linked"),
        ("GET", "/api/services/v2"),
        ("GET", "/api/compute_space_logs"),
        ("POST", "/restart_router"),
    ],
)
def test_a_scoped_token_is_never_the_owner(client: TestClient[Litestar], method: str, path: str) -> None:
    _, token = _create(client)
    assert client.request(method, path, headers=_auth(token), json={}).status_code == 401


def test_an_app_can_call_a_service_its_manifest_does_not_declare(
    client: TestClient[Litestar], proxied: AsyncMock
) -> None:
    assert _call(client, CONSUMER_TOKEN, SVC_OTHER).status_code == 200
    assert dict(proxied.await_args.kwargs["extra_headers"])["X-OpenHost-Consumer-Id"] == CONSUMER_APP_ID


def test_call_by_url_checks_the_version_and_needs_a_service(client: TestClient[Litestar]) -> None:
    assert _call(client, CONSUMER_TOKEN, SVC_OTHER, **{"X-OpenHost-Service-Version": ">=2"}).status_code == 503
    assert client.get(BY_URL, headers=_auth(CONSUMER_TOKEN)).status_code == 400


def test_deleting_or_expiring_a_token_ends_its_access(client: TestClient[Litestar], cfg: Config) -> None:
    token_id, token = _create(client)
    assert client.delete(f"/api/scoped-tokens/{token_id}", headers=_auth("full")).status_code == 204
    assert _call(client, token).status_code == 401
    with closing(open_db(cfg)) as db:
        assert db.execute("SELECT COUNT(*) FROM token_permissions").fetchone()[0] == 0
        _, old = create_scoped_token(db, "old", [SVC_DATA], datetime.now(UTC) - timedelta(seconds=1))
        db.commit()
        assert not is_openhost_credential(old, db)
    assert _call(client, old).status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "Not Valid"},
        {"services": []},
        {"services": [{"service_url": PLATFORM_SERVICE_URL, "grants": [access_app_grant(CONSUMER_APP_ID)]}]},
        {"app_ids": ["nonexistent"]},
        {"expiry_hours": 0},
        {"expiry_hours": 1e300},
    ],
)
def test_invalid_tokens_are_refused(client: TestClient[Litestar], overrides: dict[str, Any]) -> None:
    body = {"name": "agent", "services": [{"service_url": SVC_DATA}], **overrides}
    assert client.post("/api/scoped-tokens", json=body, headers=_auth("full")).status_code == 400
    assert client.get("/api/scoped-tokens", headers=_auth("full")).json() == []


def test_token_names_are_unique(client: TestClient[Litestar]) -> None:
    _create(client)
    body = {"name": "agent", "services": [{"service_url": SVC_OTHER}]}
    assert client.post("/api/scoped-tokens", json=body, headers=_auth("full")).status_code == 400
    assert len(client.get("/api/scoped-tokens", headers=_auth("full")).json()) == 1


def test_a_caller_can_list_only_its_own_access(client: TestClient[Litestar]) -> None:
    grant_permission_v2(CONSUMER_APP_ID, SVC_DATA, "app-only")
    _, token = _create(client)
    access = client.get("/api/services/v2/access", headers=_auth(token)).json()
    assert access["name"] == "token:agent"
    assert [s["service_url"] for s in access["services"]] == [SVC_DATA]
    assert "app-only" not in [g["grant"] for g in access["services"][0]["grants"]]
    assert {p["app_name"] for p in access["services"][0]["providers"]} == {"data-provider-a", "data-provider-b"}

    def providers(service: str) -> list[Any]:
        found: list[Any] = client.get(
            "/api/services/v2/providers", params={"service": service}, headers=_auth(token)
        ).json()["providers"]
        return found

    assert len(providers(SVC_DATA)) == 2
    assert providers(SVC_OTHER) == []


def test_a_provider_can_grant_to_a_token_by_name(client: TestClient[Litestar], cfg: Config) -> None:
    token_id, _ = _create(client)
    with closing(open_db(cfg)) as db, db:
        provider = db.execute("SELECT app_id FROM apps WHERE name = 'data-provider-a'").fetchone()["app_id"]
        db.execute("INSERT INTO app_tokens (app_id, token_hash) VALUES (?, ?)", (provider, _hash("provider")))
    body = {"consumer_app_name": "token:agent", "service_url": SVC_DATA, "grant": "folder"}
    response = client.post("/api/permissions/v2/grant_app_scoped", json=body, headers=_auth("provider"))
    assert response.status_code == 200
    held = client.get("/api/permissions/v2", params={"app_id": token_id}, headers=_auth("full")).json()
    assert {"scope": "app", "provider_app_id": provider, "grant": "folder"}.items() <= next(
        g for g in held if g["grant"] == "folder"
    ).items()
