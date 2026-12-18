from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from litestar import Litestar
from litestar.testing import TestClient

from compute_space.config import Config
from compute_space.config import set_active_config
from compute_space.core.settings_store import get_setting
from compute_space.core.space_name import SPACE_NAME_KEY
from compute_space.db import get_db
from compute_space.db.connection import init_db
from compute_space.web.routes.api.space_name import api_space_name_routes

from ._litestar_helpers import auth_cookie
from ._litestar_helpers import make_test_app
from .conftest import _make_test_config


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Config]:
    config = _make_test_config(tmp_path)
    init_db(config.db_path)
    set_active_config(config)
    yield config


def _post(client: TestClient[Litestar], name: str) -> tuple[int, str | None]:
    status = client.post("/api/settings/space_name", json={"name": name}).status_code
    with closing(get_db()) as db:
        return status, get_setting(db, SPACE_NAME_KEY)


def _client(cfg: Config, *, owner: bool = True) -> TestClient[Litestar]:
    client = TestClient(app=make_test_app(api_space_name_routes))
    if owner:
        client.cookies.update(auth_cookie(cfg))
    return client


def test_saves_trimmed_name(cfg: Config) -> None:
    with _client(cfg) as client:
        assert _post(client, "  Luke's Workshop  ") == (200, "Luke's Workshop")


def test_empty_name_clears_the_setting(cfg: Config) -> None:
    with _client(cfg) as client:
        _post(client, "Workshop")
        assert _post(client, "   ") == (200, None)


def test_rejects_names_over_60_characters(cfg: Config) -> None:
    with _client(cfg) as client:
        assert _post(client, "x" * 60) == (200, "x" * 60)
        assert _post(client, "y" * 61) == (400, "x" * 60)


def test_requires_owner(cfg: Config) -> None:
    with _client(cfg, owner=False) as client:
        assert _post(client, "Workshop") == (401, None)
