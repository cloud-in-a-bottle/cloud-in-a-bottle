from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from litestar import Litestar
from litestar.testing import TestClient

from compute_space.config import Config
from compute_space.core.app_id import new_app_id
from compute_space.db.connection import init_db
from compute_space.tests._litestar_helpers import auth_cookie
from compute_space.tests._litestar_helpers import make_test_app
from compute_space.tests.conftest import _make_test_config
from compute_space.web.routes.api.apps import api_apps_routes


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    cfg = _make_test_config(tmp_path)
    init_db(cfg.db_path)
    return cfg


@pytest.fixture
def client(cfg: Config) -> Iterator[TestClient[Litestar]]:
    with TestClient(app=make_test_app(api_apps_routes)) as c:
        yield c


@pytest.fixture
def cookies(cfg: Config) -> dict[str, str]:
    return auth_cookie(cfg)


def _seed_app(db_path: str, status: str = "running", manifest_raw: str | None = None) -> str:
    app_id = new_app_id()
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, local_port, status, manifest_raw) "
            "VALUES (?, 'myapp', '1.0', '/r', 19500, ?, ?)",
            (app_id, status, manifest_raw),
        )
        db.commit()
    return app_id


def _status(db_path: str, app_id: str) -> str:
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute("SELECT status FROM apps WHERE app_id = ?", (app_id,)).fetchone()[0]


def test_wipe_returns_202_marks_building_and_starts_worker(
    cfg: Config, client: TestClient[Litestar], cookies: dict[str, str]
) -> None:
    app_id = _seed_app(cfg.db_path)

    with patch("compute_space.core.app_wipe.Thread") as Thread:
        client.cookies.update(cookies)
        resp = client.post(f"/wipe_data_restart/{app_id}")

    assert resp.status_code == 202
    assert resp.json() == {"ok": True}
    Thread.return_value.start.assert_called_once()
    assert _status(cfg.db_path, app_id) == "building"


@pytest.mark.parametrize("status", ["building", "starting", "removing"])
def test_wipe_refuses_while_the_app_is_busy(
    cfg: Config, client: TestClient[Litestar], cookies: dict[str, str], status: str
) -> None:
    app_id = _seed_app(cfg.db_path, status=status)

    with patch("compute_space.core.app_wipe.Thread") as Thread:
        client.cookies.update(cookies)
        resp = client.post(f"/wipe_data_restart/{app_id}")

    assert resp.status_code == 409
    body = resp.json()
    assert body["status_code"] == 409
    assert body["detail"]
    Thread.assert_not_called()
    assert _status(cfg.db_path, app_id) == status


def test_wipe_refuses_an_archive_app_while_the_archive_mount_is_down(
    cfg: Config, client: TestClient[Litestar], cookies: dict[str, str]
) -> None:
    app_id = _seed_app(cfg.db_path, manifest_raw="[data]\napp_archive = true\n")

    with (
        patch("compute_space.core.archive_backend.is_archive_dir_healthy", return_value=False),
        patch("compute_space.core.app_wipe.Thread") as Thread,
    ):
        client.cookies.update(cookies)
        resp = client.post(f"/wipe_data_restart/{app_id}")

    assert resp.status_code == 503
    assert "archive" in resp.json()["detail"].lower()
    Thread.assert_not_called()
    assert _status(cfg.db_path, app_id) == "running"


def test_wipe_404_when_app_missing(client: TestClient[Litestar], cookies: dict[str, str]) -> None:
    with patch("compute_space.core.app_wipe.Thread") as Thread:
        client.cookies.update(cookies)
        resp = client.post(f"/wipe_data_restart/{new_app_id()}")

    assert resp.status_code == 404
    Thread.assert_not_called()


def test_wipe_marks_error_if_the_worker_cannot_start(
    cfg: Config, client: TestClient[Litestar], cookies: dict[str, str]
) -> None:
    app_id = _seed_app(cfg.db_path)
    failing_thread = MagicMock()
    failing_thread.return_value.start.side_effect = RuntimeError("can't start new thread")

    with patch("compute_space.core.app_wipe.Thread", failing_thread):
        client.cookies.update(cookies)
        resp = client.post(f"/wipe_data_restart/{app_id}")

    assert resp.status_code == 503
    assert "worker" in resp.json()["detail"].lower()
    assert _status(cfg.db_path, app_id) == "error"
