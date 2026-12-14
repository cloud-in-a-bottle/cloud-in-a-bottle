import json
import os
import stat
from pathlib import Path

import pytest

from openhost_system_agent.migrations.migration_log import current_host_version
from openhost_system_agent.migrations.migration_log import read_log
from openhost_system_agent.migrations.registry import REGISTRY
from openhost_system_agent.migrations.runner import apply_system_migrations
from openhost_system_agent.migrations.versions import v0016_retry_default_apps_failed_on_row_access as migration

ROW_ERROR = "insert_and_deploy: tuple indices must be integers or slices, not str"


def _write(path: Path, state: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    path.chmod(0o640)


@pytest.fixture
def sentinel(tmp_path: Path) -> Path:
    path = tmp_path / "openhost/default_apps.json"
    _write(
        path,
        {
            "backup": {"status": "failed", "attempts": 3, "error": ROW_ERROR},
            "catalog": {"status": "failed", "attempts": 2, "error": f"unexpected: {ROW_ERROR.split(': ', 1)[1]}"},
            "network": {"status": "failed", "attempts": 3, "error": "clone: Could not resolve host: github.com"},
            "file_browser": {"status": "ok", "attempts": 1, "error": None},
            "malformed": "not-a-dict",
        },
    )
    return path


def test_resets_only_entries_that_failed_on_the_row_bug(sentinel: Path) -> None:
    migration.migrate(sentinel.parent)
    state = json.loads(sentinel.read_text())
    assert state["backup"] == {"status": "failed", "attempts": 0, "error": ROW_ERROR}
    assert state["catalog"]["attempts"] == 0
    assert state["network"]["attempts"] == 3
    assert state["file_browser"] == {"status": "ok", "attempts": 1, "error": None}
    assert state["malformed"] == "not-a-dict"
    assert stat.S_IMODE(sentinel.stat().st_mode) == 0o640
    assert sorted(os.listdir(sentinel.parent)) == ["default_apps.json"]


def test_rerun_leaves_the_file_alone(sentinel: Path) -> None:
    migration.migrate(sentinel.parent)
    migrated = sentinel.read_bytes()
    inode = sentinel.stat().st_ino
    migration.migrate(sentinel.parent)
    assert sentinel.read_bytes() == migrated
    assert sentinel.stat().st_ino == inode


@pytest.mark.parametrize("content", ["", "not json", "[1, 2]", '{"backup": "failed"}'])
def test_unusable_sentinel_is_left_alone(tmp_path: Path, content: str) -> None:
    path = tmp_path / "default_apps.json"
    path.write_text(content)
    migration.migrate(tmp_path)
    assert path.read_text() == content


def test_missing_sentinel_or_data_dir_is_noop(tmp_path: Path) -> None:
    migration.migrate(tmp_path)
    migration.migrate(tmp_path / "missing")
    assert os.listdir(tmp_path) == []


def test_rejects_symlinked_sentinel(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    _write(target, {"backup": {"status": "failed", "attempts": 3, "error": ROW_ERROR}})
    data_dir = tmp_path / "openhost"
    data_dir.mkdir()
    (data_dir / "default_apps.json").symlink_to(target)
    with pytest.raises(OSError):
        migration.migrate(data_dir)
    assert json.loads(target.read_text())["backup"]["attempts"] == 3


def test_rejects_symlinked_data_dir(tmp_path: Path, sentinel: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(sentinel.parent)
    with pytest.raises(OSError):
        migration.migrate(link)
    assert json.loads(sentinel.read_text())["backup"]["attempts"] == 3


def test_runner_applies_it_to_the_configured_data_dir(
    tmp_path: Path, sentinel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "migrations.jsonl"
    ledger.write_text('{"version":15,"success":true}\n')
    monkeypatch.setenv("OPENHOST_DATA_DIR", str(sentinel.parent))
    monkeypatch.setattr("openhost_system_agent.migrations.runner.require_router_stopped", lambda: None)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    registry = [step for step in REGISTRY if step.version <= 16]
    assert apply_system_migrations(str(ledger), registry) == [16]
    assert current_host_version(read_log(str(ledger))) == 16
    assert json.loads(sentinel.read_text())["backup"]["attempts"] == 0
    assert apply_system_migrations(str(ledger), registry) == []
