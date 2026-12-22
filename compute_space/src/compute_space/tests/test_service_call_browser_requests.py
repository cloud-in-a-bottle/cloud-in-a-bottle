"""Service calls made from an app's page with the owner's session cookie."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.response.base import ASGIResponse
from litestar.response.streaming import ASGIStreamingResponse
from litestar.testing import TestClient

from compute_space.config import provide_config
from compute_space.core.auth.auth import SESSION_COOKIE_NAME
from compute_space.core.auth.auth import create_session
from compute_space.db import provide_db
from compute_space.tests.conftest import _make_test_config
from compute_space.tests.conftest import open_db
from compute_space.tests.test_provider_selection import CONSUMER_TOKEN
from compute_space.tests.test_provider_selection import _seed_consumer
from compute_space.tests.test_provider_selection import _seed_providers
from compute_space.web.routes.services_v2 import services_v2_routes

CALL_URL = "/api/services/v2/call/data/items"
APP_ORIGIN = "http://data-aggregator.testzone.local"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    proxy = AsyncMock(return_value=ASGIResponse(body=b"{}", media_type="application/json"))
    monkeypatch.setattr("compute_space.web.routes.services_v2.proxy_http_request", proxy)
    return proxy


@pytest.fixture
def client(tmp_path: Path, provider: AsyncMock) -> Iterator[TestClient[Litestar]]:
    cfg = _make_test_config(tmp_path, port=20600)
    _seed_consumer(cfg.db_path)
    _seed_providers(cfg.db_path)
    with closing(open_db(cfg)) as db, db:
        db.execute("INSERT INTO users (user_id, username, password_hash) VALUES (1, 'owner', '')")
        session = create_session(1, db)
    app = Litestar(
        route_handlers=[services_v2_routes],
        dependencies={"config": Provide(provide_config, sync_to_thread=False), "db": Provide(provide_db)},
        openapi_config=None,
    )
    with TestClient(app=app) as c:
        for name in ("Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest"):
            c.headers.pop(name, None)
        c.headers.update({"Cookie": f"{SESSION_COOKIE_NAME}={session}", "Origin": APP_ORIGIN})
        yield c


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("fetch_metadata", [{}, {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}])
def test_app_js_can_call_a_service(
    client: TestClient[Litestar], provider: AsyncMock, method: str, fetch_metadata: dict[str, str]
) -> None:
    assert client.request(method, CALL_URL, headers=fetch_metadata).status_code == 200
    provider.assert_awaited_once()


@pytest.mark.parametrize("dest", ["document", "iframe"])
def test_a_service_call_is_not_a_page(client: TestClient[Litestar], provider: AsyncMock, dest: str) -> None:
    response = client.post(CALL_URL, headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": dest})
    assert response.status_code == 401
    provider.assert_not_awaited()


@pytest.mark.parametrize("status", [200, 403])
@pytest.mark.parametrize("auth", [{}, {"Cookie": "", "X-OpenHost-Authorization": f"Bearer {CONSUMER_TOKEN}"}])
def test_responses_are_marked_api_only(
    client: TestClient[Litestar], provider: AsyncMock, status: int, auth: dict[str, str]
) -> None:
    provider.return_value = ASGIResponse(
        body=b'{"required_grant": {"grant": "read", "scope": "global"}}',
        status_code=status,
        headers=[("Content-Security-Policy", "default-src 'self'")],
    )
    response = client.get(CALL_URL, headers=auth)
    assert response.status_code == status
    # Browsers enforce every policy sent, so the provider's own can only add restrictions.
    assert response.headers.get_list("content-security-policy") == ["default-src 'self'", "sandbox"]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_streamed_responses_are_marked_api_only(client: TestClient[Litestar], provider: AsyncMock) -> None:
    provider.return_value = ASGIStreamingResponse(iterator=iter([b"a", b"b"]), media_type="text/html")
    response = client.get(CALL_URL)
    assert response.content == b"ab"
    assert response.headers["content-security-policy"] == "sandbox"
