from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from compute_space.config import Config
from compute_space.core.app_checkouts import app_checkout_dir
from compute_space.core.app_id import new_app_id
from compute_space.core.app_wipe import wipe_data_restart_background
from compute_space.core.containers import app_build_log_path
from compute_space.core.containers import app_container_name
from compute_space.core.containers import app_log_dir
from compute_space.core.data import wipe_app_data
from compute_space.tests.conftest import _make_test_config

ARCHIVE_MANIFEST = "[data]\napp_archive = true\n"


def _tiers(cfg: Config, app_name: str) -> list[Path]:
    return [
        Path(cfg.persistent_data_dir) / "app_data" / app_name,
        Path(cfg.temporary_data_dir) / "app_temp_data" / app_name,
        Path(cfg.app_archive_dir) / app_name,
    ]


def _fill(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "file.txt").write_text("x")


def _seed_app(db_path: str, name: str, container_id: str | None = None, manifest_raw: str | None = None) -> str:
    app_id = new_app_id()
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, local_port, status, container_id, manifest_raw) "
            "VALUES (?, ?, '1.0', '/repo', 19500, 'building', ?, ?)",
            (app_id, name, container_id, manifest_raw),
        )
        db.commit()
    return app_id


def _row(db_path: str, app_id: str) -> tuple[str, str | None, str | None]:
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute(
            "SELECT status, error_message, container_id FROM apps WHERE app_id = ?", (app_id,)
        ).fetchone()


def test_wipe_app_data_deletes_every_tier_and_keeps_checkout_logs_and_other_apps(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    for path in _tiers(cfg, "myapp") + _tiers(cfg, "other"):
        _fill(path)
    checkout = Path(app_checkout_dir(cfg.temporary_data_dir, "myapp"))
    logs = Path(app_log_dir("myapp", cfg.temporary_data_dir))
    _fill(checkout)
    _fill(logs)

    wipe_app_data("myapp", cfg.persistent_data_dir, cfg.temporary_data_dir, cfg.app_archive_dir)

    assert not any(path.exists() for path in _tiers(cfg, "myapp"))
    assert all((path / "file.txt").exists() for path in _tiers(cfg, "other"))
    assert (checkout / "file.txt").exists()
    assert (logs / "file.txt").exists()


def test_wipe_app_data_skips_tiers_the_app_never_had(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    _fill(_tiers(cfg, "myapp")[0])

    wipe_app_data("myapp", cfg.persistent_data_dir, cfg.temporary_data_dir, cfg.app_archive_dir)

    assert not any(path.exists() for path in _tiers(cfg, "myapp"))


def test_worker_stops_wipes_and_reloads(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    app_id = _seed_app(cfg.db_path, "myapp", container_id="c1")
    for path in _tiers(cfg, "myapp") + _tiers(cfg, "other"):
        _fill(path)
    checkout = Path(app_checkout_dir(cfg.temporary_data_dir, "myapp"))
    _fill(checkout)

    with (
        patch("compute_space.core.app_wipe.stop_app_process") as stop_app_process,
        patch("compute_space.core.app_wipe.container_exists", return_value=False),
        patch("compute_space.core.app_wipe.reload_app_background") as reload_app,
    ):
        wipe_data_restart_background(app_id, cfg)

    stop_app_process.assert_called_once()
    assert not any(path.exists() for path in _tiers(cfg, "myapp"))
    assert all((path / "file.txt").exists() for path in _tiers(cfg, "other"))
    assert (checkout / "file.txt").exists()
    reload_app.assert_called_once_with(app_id, "/repo", cfg)
    assert _row(cfg.db_path, app_id) == ("building", None, None)
    assert "app data wiped" in Path(app_build_log_path("myapp", cfg.temporary_data_dir)).read_text()


def test_worker_deletes_nothing_while_a_container_survives(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    app_id = _seed_app(cfg.db_path, "myapp", container_id="c1")
    for path in _tiers(cfg, "myapp"):
        _fill(path)

    with (
        patch("compute_space.core.app_wipe.stop_app_process"),
        patch("compute_space.core.app_wipe.stop_container") as stop_container,
        patch("compute_space.core.app_wipe.container_exists", return_value=True),
        patch("compute_space.core.app_wipe.reload_app_background") as reload_app,
    ):
        wipe_data_restart_background(app_id, cfg)

    stop_container.assert_called_once_with(app_container_name("myapp"))
    assert all((path / "file.txt").exists() for path in _tiers(cfg, "myapp"))
    reload_app.assert_not_called()
    status, error, container_id = _row(cfg.db_path, app_id)
    assert status == "error"
    assert error is not None and "still exists" in error
    assert container_id == "c1"


def test_worker_deletes_nothing_when_the_archive_mount_is_down(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    app_id = _seed_app(cfg.db_path, "myapp", manifest_raw=ARCHIVE_MANIFEST)
    for path in _tiers(cfg, "myapp"):
        _fill(path)

    with (
        patch("compute_space.core.app_wipe.stop_app_process"),
        patch("compute_space.core.app_wipe.container_exists", return_value=False),
        patch("compute_space.core.archive_backend.is_archive_dir_healthy", return_value=False),
        patch("compute_space.core.app_wipe.reload_app_background") as reload_app,
    ):
        wipe_data_restart_background(app_id, cfg)

    assert all((path / "file.txt").exists() for path in _tiers(cfg, "myapp"))
    reload_app.assert_not_called()
    status, error, _ = _row(cfg.db_path, app_id)
    assert status == "error"
    assert error is not None and "archive mount" in error
