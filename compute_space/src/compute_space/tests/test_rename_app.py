"""Tests for the ``/rename_app/<app_id>`` endpoint, focused on the three-tier directory rename (``app_data``, ``app_temp_data``, ``app_archive``) and the partial-failure rollback that keeps on-disk and DB state consistent when one tier fails (e.g. a transient JuiceFS mount drop)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from litestar import Litestar
from litestar.testing import TestClient

import compute_space.web.routes.api.apps as apps_routes
from compute_space.core.app_checkouts import app_checkout_dir
from compute_space.core.app_id import new_app_id
from compute_space.core.apps import move_clone_to_app_checkout_dir
from compute_space.db.connection import init_db
from compute_space.tests._litestar_helpers import auth_cookie
from compute_space.tests._litestar_helpers import make_test_app
from compute_space.tests.conftest import _make_test_config
from compute_space.web.routes.api.apps import api_apps_routes


@pytest.fixture
def cfg_factory(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Returns a factory because some tests want to vary the port across runs."""

    def _make(port: int) -> Any:
        cfg = _make_test_config(tmp_path_factory.mktemp(f"rename-{port}"), port=port)
        init_db(cfg.db_path)
        return cfg

    return _make


def _client(cfg: Any) -> TestClient[Litestar]:
    return TestClient(app=make_test_app(api_apps_routes))


def _post_rename(
    cfg: Any, app_id: str, new_name: str, *, mock_archive_healthy: bool = True
) -> tuple[int, dict | None]:
    """Drive the rename_app route via a Litestar TestClient.

    Mocks the archive-health gate (these tests exercise the directory rename
    itself) unless ``mock_archive_healthy`` is False — in which case the
    real gate runs and disabled backends return is_archive_dir_healthy=False.
    """
    cookies = auth_cookie(cfg)
    patches: list[Any] = [mock.patch.object(apps_routes, "stop_app_process")]
    if mock_archive_healthy:
        patches.append(mock.patch.object(apps_routes.archive_backend, "is_archive_dir_healthy", return_value=True))
    with _client(cfg) as client, _stack(patches):
        client.cookies.update(cookies)
        resp = client.post(f"/rename_app/{app_id}", json={"name": new_name})
    try:
        payload = resp.json()
    except Exception:
        payload = None
    return resp.status_code, payload


class _stack:
    """Tiny ExitStack-equivalent so the with-statement reads cleanly."""

    def __init__(self, ctxs: list[Any]) -> None:
        self._ctxs = ctxs

    def __enter__(self) -> None:
        self._entered = [c.__enter__() for c in self._ctxs]

    def __exit__(self, *exc: Any) -> None:
        for c in reversed(self._ctxs):
            c.__exit__(*exc)


def _seed_app_row(db_path: str, name: str, port: int = 19500, status: str = "stopped") -> str:
    """Insert a minimal apps row.  The archive-health gate that would
    normally 503 on disabled-backend zones is mocked in ``_post_rename``.
    Returns the freshly minted app_id."""
    app_id = new_app_id()
    db = sqlite3.connect(db_path)
    try:
        db.execute(
            """INSERT INTO apps (app_id, name, version, repo_path, local_port, status)
               VALUES (?, ?, '1.0', ?, ?, ?)""",
            (app_id, name, f"/tmp/repo/{name}", port, status),
        )
        db.commit()
    finally:
        db.close()
    return app_id


def _archive_parent(cfg: Any) -> Path:
    """The EFFECTIVE archive parent for the zone's current backend.

    Fresh test DBs default to backend='local', so this is the local archive
    dir; a test that flips the row to 's3' gets the JuiceFS mountpoint.
    """
    db = sqlite3.connect(cfg.db_path)
    try:
        return Path(apps_routes.archive_backend.effective_archive_dir(cfg, db))
    finally:
        db.close()


def _tier_parents(cfg: Any) -> dict[str, Path]:
    """Single source of truth mapping tier name -> host-side parent dir."""
    return {
        "app_data": Path(cfg.persistent_data_dir) / "app_data",
        "app_temp_data": Path(cfg.temporary_data_dir) / "app_temp_data",
        "app_archive": _archive_parent(cfg),
    }


def _make_per_app_dirs(cfg: Any, app_name: str, tiers: list[str]) -> dict[str, Path]:
    """Pre-create per-app subdirs under each named tier with a sentinel file so we can verify the rename actually moved content rather than creating an empty new dir."""
    parents = _tier_parents(cfg)
    out: dict[str, Path] = {}
    for tier in tiers:
        d = parents[tier] / app_name
        d.mkdir(parents=True, exist_ok=True)
        (d / "sentinel.txt").write_text(tier)
        out[tier] = d
    return out


def test_rename_renames_all_three_tiers(cfg_factory: Any) -> None:
    """A rename must move app_data, app_temp_data, AND app_archive subdirectories; forgetting the archive tier would orphan its contents under the old name."""
    cfg = cfg_factory(20200)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data", "app_archive"])

    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 200, payload

    parents = _tier_parents(cfg)
    for tier, parent in parents.items():
        assert not (parent / "old-name").exists(), tier
        assert (parent / "new-name" / "sentinel.txt").read_text() == tier


def test_rename_skips_missing_tier_without_error(cfg_factory: Any) -> None:
    """An app that never opted into app_archive has no subdir under the archive tier; rename_app must skip it cleanly rather than fail on a missing source."""
    cfg = cfg_factory(20201)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])

    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 200, payload
    assert not (_archive_parent(cfg) / "new-name").exists()


def test_rename_preserves_router_logs_but_never_uses_old_app_writable_log(cfg_factory: Any) -> None:
    cfg = cfg_factory(20220)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    canary = Path(cfg.temporary_data_dir) / "canary"
    canary.write_text("untouched")
    old_temp = Path(cfg.temporary_data_dir) / "app_temp_data" / "old-name"
    (old_temp / "docker.log").symlink_to(canary)
    old_logs = Path(cfg.temporary_data_dir) / "app_logs" / "old-name"
    old_logs.mkdir(parents=True)
    (old_logs / "docker.log").write_text("router build log\n")

    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 200, payload
    assert canary.read_text() == "untouched"
    new_logs = Path(cfg.temporary_data_dir) / "app_logs" / "new-name"
    assert (new_logs / "docker.log").read_text() == "router build log\n"
    assert (Path(cfg.temporary_data_dir) / "app_temp_data" / "new-name" / "docker.log").is_symlink()


def test_rename_refuses_symlinked_log_parent(cfg_factory: Any) -> None:
    cfg = cfg_factory(20221)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    outside = Path(cfg.temporary_data_dir) / "outside"
    outside_logs = outside / "app_logs"
    outside_logs.mkdir(parents=True)
    (outside_logs / "old-name").mkdir()
    (outside_logs / "old-name" / "docker.log").write_text("not ours")
    # The symlink sits on app_logs itself, so the rename that follows must not be
    # redirected through it.
    (Path(cfg.temporary_data_dir) / "app_logs").symlink_to(outside_logs, target_is_directory=True)

    status, payload = _post_rename(cfg, app_id, "new-name")

    assert status == 500, payload
    assert "Could not open log parent" in payload["extra"]["output"]
    assert not (outside_logs / "new-name").exists()
    assert (Path(cfg.persistent_data_dir) / "app_data" / "old-name").exists()


def test_rename_refuses_symlink_above_log_parent(cfg_factory: Any) -> None:
    cfg = cfg_factory(20222)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    # temporary_data_dir itself is a symlink: the log parent can only be reached through it.
    temp = Path(cfg.temporary_data_dir)
    target = temp.parent / f"{temp.name}-target"
    os.rename(temp, target)
    temp.symlink_to(target, target_is_directory=True)

    status, payload = _post_rename(cfg, app_id, "new-name")

    assert status == 500, payload
    assert "Could not open log parent" in payload["extra"]["output"]
    assert (Path(cfg.persistent_data_dir) / "app_data" / "old-name").exists()


def test_rename_refuses_when_the_new_log_directory_already_exists(cfg_factory: Any) -> None:
    cfg = cfg_factory(20223)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    old_logs = Path(cfg.temporary_data_dir) / "app_logs" / "old-name"
    old_logs.mkdir(parents=True)
    (old_logs / "docker.log").write_text("this app's log")
    new_logs = Path(cfg.temporary_data_dir) / "app_logs" / "new-name"
    new_logs.mkdir()
    (new_logs / "docker.log").write_text("someone else's log")

    status, payload = _post_rename(cfg, app_id, "new-name")

    # The logs must not be left behind under the old name, nor swapped for the other directory's.
    assert status == 500, payload
    assert "already exists" in payload["extra"]["output"]
    assert (old_logs / "docker.log").read_text() == "this app's log"
    assert (new_logs / "docker.log").read_text() == "someone else's log"
    assert (Path(cfg.persistent_data_dir) / "app_data" / "old-name").exists()


def test_rename_refuses_an_existing_new_log_directory_when_the_app_has_none(cfg_factory: Any) -> None:
    cfg = cfg_factory(20225)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    logs_parent = Path(cfg.temporary_data_dir) / "app_logs"
    new_logs = logs_parent / "new-name"
    new_logs.mkdir(parents=True)
    (new_logs / "docker.log").write_text("someone else's log")

    status, payload = _post_rename(cfg, app_id, "new-name")

    # The app must not end up writing its logs into a directory that was already there.
    assert status == 500, payload
    assert "already exists" in payload["extra"]["output"]
    assert (new_logs / "docker.log").read_text() == "someone else's log"
    assert (Path(cfg.persistent_data_dir) / "app_data" / "old-name").exists()


def test_rename_rollback_on_archive_failure(cfg_factory: Any) -> None:
    """If the archive-tier rename fails partway through (e.g. JuiceFS mount transiently unhealthy), the previously-renamed app_data and app_temp_data dirs must be rolled back so on-disk state matches the unchanged DB rows."""
    cfg = cfg_factory(20202)
    app_id = _seed_app_row(cfg.db_path, "old-name", status="running")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data", "app_archive"])

    real_rename = os.rename
    archive_root = os.path.realpath(str(_archive_parent(cfg)))

    def flaky_rename(src: str, dst: str) -> None:
        if os.path.realpath(os.path.dirname(src)) == archive_root:
            raise OSError(28, "simulated transient mount failure")
        real_rename(src, dst)

    cookies = auth_cookie(cfg)
    with (
        mock.patch("os.rename", side_effect=flaky_rename),
        mock.patch.object(apps_routes, "stop_app_process"),
        mock.patch.object(apps_routes.archive_backend, "is_archive_dir_healthy", return_value=True),
        _client(cfg) as client,
    ):
        client.cookies.update(cookies)
        resp = client.post(f"/rename_app/{app_id}", json={"name": "new-name"})
    payload = resp.json()

    assert resp.status_code == 500, payload
    assert payload["extra"]["output"].startswith("Failed to rename app data directories:")

    for tier, parent in _tier_parents(cfg).items():
        assert (parent / "old-name").exists(), f"{tier} not rolled back"
        assert not (parent / "new-name").exists(), f"{tier} leaked partial rename"

    db = sqlite3.connect(cfg.db_path)
    try:
        rows = db.execute("SELECT name, status FROM apps").fetchall()
    finally:
        db.close()
    assert [(r[0], r[1]) for r in rows] == [("old-name", "running")], rows


def test_rename_rolls_the_log_directory_back_when_a_later_tier_fails(cfg_factory: Any) -> None:
    cfg = cfg_factory(20224)
    app_id = _seed_app_row(cfg.db_path, "old-name", status="running")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data", "app_archive"])
    old_logs = Path(cfg.temporary_data_dir) / "app_logs" / "old-name"
    old_logs.mkdir(parents=True)
    (old_logs / "docker.log").write_text("router build log\n")
    real_rename = os.rename
    archive_root = os.path.realpath(str(_archive_parent(cfg)))

    def flaky_rename(src: str, dst: str) -> None:
        if os.path.realpath(os.path.dirname(src)) == archive_root:
            raise OSError(28, "simulated transient mount failure")
        real_rename(src, dst)

    cookies = auth_cookie(cfg)
    with (
        mock.patch("os.rename", side_effect=flaky_rename),
        mock.patch.object(apps_routes, "stop_app_process"),
        mock.patch.object(apps_routes.archive_backend, "is_archive_dir_healthy", return_value=True),
        _client(cfg) as client,
    ):
        client.cookies.update(cookies)
        resp = client.post(f"/rename_app/{app_id}", json={"name": "new-name"})

    assert resp.status_code == 500, resp.json()
    logs_parent = Path(cfg.temporary_data_dir) / "app_logs"
    assert (old_logs / "docker.log").read_text() == "router build log\n"
    assert not (logs_parent / "new-name").exists()


def test_rename_refuses_archive_using_app_when_archive_unhealthy(cfg_factory: Any) -> None:
    """An app with app_archive=true cannot be renamed while the JuiceFS
    mount is transiently dead — would orphan the archive subdir under
    the old name."""
    cfg = cfg_factory(20299)

    # Seed an app whose manifest opts into app_archive.
    app_id = new_app_id()
    db = sqlite3.connect(cfg.db_path)
    try:
        db.execute(
            """INSERT INTO apps (app_id, name, version, repo_path, local_port, status, manifest_raw)
               VALUES (?, ?, '1.0', ?, ?, 'running', ?)""",
            (app_id, "old-name", "/tmp/repo/old-name", 19500, "[data]\napp_archive = true\n"),
        )
        db.commit()
    finally:
        db.close()
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data", "app_archive"])

    cookies = auth_cookie(cfg)
    with (
        mock.patch.object(apps_routes, "stop_app_process"),
        mock.patch.object(apps_routes.archive_backend, "is_archive_dir_healthy", return_value=False),
        _client(cfg) as client,
    ):
        client.cookies.update(cookies)
        resp = client.post(f"/rename_app/{app_id}", json={"name": "new-name"})
    payload = resp.json()
    assert resp.status_code == 503, payload
    assert "Archive backend" in payload["detail"], payload

    parents_present = {
        "app_data": Path(cfg.persistent_data_dir) / "app_data",
        "app_temp_data": Path(cfg.temporary_data_dir) / "app_temp_data",
    }
    for tier, parent in parents_present.items():
        assert (parent / "old-name").exists(), tier
        assert not (parent / "new-name").exists(), tier


def test_rename_rollback_continues_when_a_rollback_rename_itself_fails(cfg_factory: Any) -> None:
    """If a rollback rename also fails, the endpoint must still return 500 surfacing the original forward-rename failure (not the rollback failure), continue rolling back the other renamed tiers, and restore the DB status field."""
    cfg = cfg_factory(20203)
    app_id = _seed_app_row(cfg.db_path, "old-name", status="running")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data", "app_archive"])

    real_rename = os.rename
    archive_root = os.path.realpath(str(_archive_parent(cfg)))
    app_temp_root = os.path.realpath(str(Path(cfg.temporary_data_dir) / "app_temp_data"))

    def flaky_rename(src: str, dst: str) -> None:
        parent = os.path.realpath(os.path.dirname(src))
        if parent == archive_root and os.path.basename(src) == "old-name":
            raise OSError(28, "simulated transient archive mount failure")
        if parent == app_temp_root and os.path.basename(src) == "new-name":
            raise OSError(5, "simulated rollback rename failure")
        real_rename(src, dst)

    cookies = auth_cookie(cfg)
    with (
        mock.patch("os.rename", side_effect=flaky_rename),
        mock.patch.object(apps_routes, "stop_app_process"),
        mock.patch.object(apps_routes.archive_backend, "is_archive_dir_healthy", return_value=True),
        _client(cfg) as client,
    ):
        client.cookies.update(cookies)
        resp = client.post(f"/rename_app/{app_id}", json={"name": "new-name"})
    payload = resp.json()

    assert resp.status_code == 500, payload
    assert "transient archive mount failure" in payload["extra"]["output"], payload

    parents = _tier_parents(cfg)
    assert (parents["app_data"] / "old-name").exists()
    assert not (parents["app_data"] / "new-name").exists()
    assert (parents["app_archive"] / "old-name").exists()
    assert not (parents["app_archive"] / "new-name").exists()
    assert (parents["app_temp_data"] / "new-name").exists()
    assert not (parents["app_temp_data"] / "old-name").exists()

    db = sqlite3.connect(cfg.db_path)
    try:
        rows = db.execute("SELECT name, status FROM apps").fetchall()
    finally:
        db.close()
    assert [(r[0], r[1]) for r in rows] == [("old-name", "running")], rows


def test_rename_non_archive_app_works_with_disabled_backend(cfg_factory: Any) -> None:
    """An app that doesn't use the archive tier (no app_archive, no
    access_all_app_data) must rename successfully on a fresh zone where the
    archive backend is the default 'disabled'.  Pre-fix, the gate
    blocked all renames whenever the backend was unhealthy."""
    cfg = cfg_factory(20305)

    app_id = new_app_id()
    db = sqlite3.connect(cfg.db_path)
    try:
        db.execute(
            """INSERT INTO apps (app_id, name, version, repo_path, local_port, status, manifest_raw)
               VALUES (?, ?, '1.0', ?, ?, 'stopped', ?)""",
            (app_id, "plain", "/tmp/repo/plain", 19510, "[data]\napp_data = true\n"),
        )
        db.commit()
    finally:
        db.close()
    _make_per_app_dirs(cfg, "plain", ["app_data", "app_temp_data"])

    # Don't mock is_archive_dir_healthy — let it return False for the
    # default disabled backend so the test exercises the real gate.
    status, payload = _post_rename(cfg, app_id, "renamed", mock_archive_healthy=False)
    assert status == 200, payload
    assert payload is not None
    assert payload["name"] == "renamed"


def test_rename_moves_local_archive_data(cfg_factory: Any) -> None:
    """On the default 'local' archive backend, renaming an archive-using app
    must move its archive subdir under the JuiceFS mountpoint (<old> ->
    <new>), not orphan it.  The archive tier is always the JuiceFS mount, so
    the effective archive parent is ``app_archive_dir`` for every backend."""
    cfg = cfg_factory(20260)
    # Fresh DB defaults to backend='local'; the archive parent is the mount.
    archive_parent = _archive_parent(cfg)
    assert archive_parent == Path(cfg.app_archive_dir)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    # Seed data across all three tiers, archive on the LOCAL backend path.
    for tier, parent in _tier_parents(cfg).items():
        d = parent / "old-name"
        d.mkdir(parents=True, exist_ok=True)
        (d / "sentinel.txt").write_text(tier)

    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 200, payload

    assert not (archive_parent / "old-name").exists()
    assert (archive_parent / "new-name" / "sentinel.txt").read_text() == "app_archive"


def test_rename_moves_checkout_and_allows_old_name_reuse(cfg_factory: Any, tmp_path: Path) -> None:
    cfg = cfg_factory(20306)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    checkout = Path(app_checkout_dir(cfg.temporary_data_dir, "old-name"))
    checkout.mkdir(parents=True)
    (checkout / "source.txt").write_text("original")
    with sqlite3.connect(cfg.db_path) as db:
        db.execute("UPDATE apps SET repo_path = ? WHERE app_id = ?", (str(checkout), app_id))
    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 200, payload
    renamed = Path(app_checkout_dir(cfg.temporary_data_dir, "new-name"))
    with sqlite3.connect(cfg.db_path) as db:
        assert db.execute("SELECT repo_path FROM apps WHERE app_id = ?", (app_id,)).fetchone()[0] == str(renamed)
    assert not checkout.exists()
    clone = tmp_path / "clone/repo"
    clone.mkdir(parents=True)
    (clone / "source.txt").write_text("replacement")
    move_clone_to_app_checkout_dir(str(clone), "old-name", cfg)
    assert (renamed / "source.txt").read_text() == "original"
    assert (checkout / "source.txt").read_text() == "replacement"


def test_rename_checkout_failure_rolls_back_data(cfg_factory: Any) -> None:
    cfg = cfg_factory(20307)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    data_dirs = _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    checkout = Path(app_checkout_dir(cfg.temporary_data_dir, "old-name"))
    checkout.mkdir(parents=True)
    real_rename = os.rename

    def fail_checkout(src: str, dst: str) -> None:
        if src == str(checkout):
            raise OSError("checkout busy")
        real_rename(src, dst)

    with mock.patch("os.rename", side_effect=fail_checkout):
        status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 500, payload
    assert checkout.is_dir()
    for directory in data_dirs.values():
        assert directory.is_dir()
        assert not directory.with_name("new-name").exists()


@pytest.mark.parametrize("stale_kind", ["directory", "file", "symlink", "dangling-symlink"])
def test_rename_replaces_unowned_checkout(cfg_factory: Any, tmp_path: Path, stale_kind: str) -> None:
    cfg = cfg_factory(20308)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    source = Path(app_checkout_dir(cfg.temporary_data_dir, "old-name"))
    destination = source.with_name("new-name")
    source.mkdir(parents=True)
    (source / "source.txt").write_text("installed")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    if stale_kind == "directory":
        destination.mkdir()
        (destination / "stale.txt").write_text("stale")
    elif stale_kind == "file":
        destination.write_text("stale")
    else:
        destination.symlink_to(outside if stale_kind == "symlink" else outside / "missing", target_is_directory=True)
    with sqlite3.connect(cfg.db_path) as db:
        db.execute("UPDATE apps SET repo_path = ? WHERE app_id = ?", (str(source), app_id))

    status, payload = _post_rename(cfg, app_id, "new-name")

    assert status == 200, payload
    assert not source.exists()
    assert not destination.is_symlink()
    assert (destination / "source.txt").read_text() == "installed"
    assert not (destination / "stale.txt").exists()
    assert (outside / "keep.txt").read_text() == "keep"
    with sqlite3.connect(cfg.db_path) as db:
        assert db.execute("SELECT repo_path FROM apps WHERE app_id = ?", (app_id,)).fetchone()[0] == str(destination)


def test_rename_keeps_checkout_owned_by_another_app(cfg_factory: Any) -> None:
    cfg = cfg_factory(20309)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _seed_app_row(cfg.db_path, "new-name", port=19501)
    destination = Path(app_checkout_dir(cfg.temporary_data_dir, "new-name"))
    destination.mkdir(parents=True)
    (destination / "keep.txt").write_text("installed")
    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 409, payload
    assert (destination / "keep.txt").read_text() == "installed"


@pytest.mark.parametrize(
    "error",
    [OSError("cleanup failed"), subprocess.CalledProcessError(1, "sudo"), subprocess.TimeoutExpired("sudo", 30)],
)
def test_rename_cleanup_failure_preserves_source(cfg_factory: Any, error: Exception) -> None:
    cfg = cfg_factory(20310)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    dirs = _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    source = Path(app_checkout_dir(cfg.temporary_data_dir, "old-name"))
    source.mkdir(parents=True)
    (source / "keep.txt").write_text("installed")
    source.with_name("new-name").mkdir()
    with mock.patch.object(apps_routes, "rmtree_with_sudo_fallback", side_effect=error):
        status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 500, payload
    assert (source / "keep.txt").read_text() == "installed"
    assert all(directory.exists() for directory in dirs.values())
    with sqlite3.connect(cfg.db_path) as db:
        assert db.execute("SELECT name, status FROM apps WHERE app_id = ?", (app_id,)).fetchone() == (
            "old-name",
            "stopped",
        )


def test_rename_rejects_symlinked_checkout_parent(cfg_factory: Any, tmp_path: Path) -> None:
    cfg = cfg_factory(20311)
    app_id = _seed_app_row(cfg.db_path, "old-name")
    _make_per_app_dirs(cfg, "old-name", ["app_data", "app_temp_data"])
    outside = tmp_path / "outside"
    (outside / "new-name").mkdir(parents=True)
    (outside / "new-name/keep.txt").write_text("keep")
    (Path(cfg.temporary_data_dir) / "app_checkouts").symlink_to(outside, target_is_directory=True)
    status, payload = _post_rename(cfg, app_id, "new-name")
    assert status == 500, payload
    assert (outside / "new-name/keep.txt").read_text() == "keep"
