"""The dashboard's view of the apps an instance was provisioned with (``core/seed_apps.py``)."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from compute_space.config import Config
from compute_space.core.default_apps import read_outcomes
from compute_space.core.seed_apps import SeedAppState
from compute_space.core.seed_apps import resolve_seed_apps
from compute_space.db.connection import init_db

from .conftest import _make_test_config

REMOTE = "https://github.com/example/photos"
VENDORED = "oauth_provider"


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Config]:
    config = _make_test_config(tmp_path).evolve(seed_apps=[REMOTE, VENDORED])
    init_db(config.db_path)
    yield config


def _insert_app(cfg: Config, name: str, repo_url: str, status: str) -> None:
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, repo_url, local_port, status)"
            " VALUES (?, ?, '1.0', ?, ?, ?, ?)",
            (f"id{name:>10}"[:12].replace(" ", "x"), name, f"/tmp/{name}", repo_url, 19000 + len(name), status),
        )
        db.commit()


def _write_sentinel(cfg: Config, state: dict[str, dict[str, object]]) -> None:
    os.makedirs(os.path.dirname(cfg.default_apps_sentinel_path), exist_ok=True)
    Path(cfg.default_apps_sentinel_path).write_text(json.dumps(state))


def _resolve(cfg: Config) -> dict[str, object]:
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        return {seed.spec: seed for seed in resolve_seed_apps(cfg, db)}


def test_no_seed_apps_resolves_to_nothing(tmp_path: Path) -> None:
    config = _make_test_config(tmp_path)
    init_db(config.db_path)
    with closing(sqlite3.connect(config.db_path)) as db:
        db.row_factory = sqlite3.Row
        assert resolve_seed_apps(config, db) == []


def test_before_any_install_every_seed_is_installing(cfg: Config) -> None:
    seeds = _resolve(cfg)
    assert set(seeds) == {REMOTE, VENDORED}
    for seed in seeds.values():
        assert seed.name is None
        assert seed.state is SeedAppState.INSTALLING


def test_remote_seed_is_found_by_its_url_and_vendored_by_its_dir(cfg: Config) -> None:
    _insert_app(cfg, "photos", REMOTE, "building")
    _insert_app(cfg, "oauth-provider", f"file://{os.path.join(cfg.apps_dir, VENDORED)}", "running")
    seeds = _resolve(cfg)
    assert (seeds[REMOTE].name, seeds[REMOTE].state) == ("photos", SeedAppState.INSTALLING)
    assert (seeds[VENDORED].name, seeds[VENDORED].state) == ("oauth-provider", SeedAppState.RUNNING)


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("building", SeedAppState.INSTALLING),
        ("starting", SeedAppState.INSTALLING),
        ("running", SeedAppState.RUNNING),
        ("error", SeedAppState.FAILED),
        ("stopped", SeedAppState.STOPPED),
        ("removing", SeedAppState.STOPPED),
    ],
)
def test_state_follows_the_installed_apps_status(cfg: Config, status: str, state: SeedAppState) -> None:
    _insert_app(cfg, "photos", REMOTE, status)
    assert _resolve(cfg)[REMOTE].state is state


def test_failed_install_without_a_row_is_failed_with_the_installers_error(cfg: Config) -> None:
    _write_sentinel(cfg, {REMOTE: {"status": "failed", "attempts": 3, "error": "clone: no such host"}})
    seed = _resolve(cfg)[REMOTE]
    assert seed.name is None
    assert seed.state is SeedAppState.FAILED
    assert seed.install_error == "clone: no such host"


def test_an_installed_row_outranks_an_old_failure(cfg: Config) -> None:
    """A retry that succeeded leaves a row; the earlier failure in the sentinel no longer describes the app."""
    _write_sentinel(cfg, {REMOTE: {"status": "failed", "attempts": 1, "error": "clone: timeout"}})
    _insert_app(cfg, "photos", REMOTE, "running")
    assert _resolve(cfg)[REMOTE].state is SeedAppState.RUNNING


def test_read_outcomes_skips_malformed_entries(cfg: Config) -> None:
    _write_sentinel(
        cfg,
        {
            REMOTE: {"status": "ok", "attempts": 1, "error": None},
            "weird": {"status": "pending"},
            "worse": {"status": "failed", "attempts": "many", "error": 5},
        },
    )
    outcomes = read_outcomes(cfg)
    assert outcomes[REMOTE].status == "ok"
    assert "weird" not in outcomes
    assert (outcomes["worse"].attempts, outcomes["worse"].error) == (0, None)
