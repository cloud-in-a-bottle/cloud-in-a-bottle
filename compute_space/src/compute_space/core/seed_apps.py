import os
import sqlite3
from enum import StrEnum

import attr

from compute_space.config import Config
from compute_space.core.default_apps import read_outcomes


class SeedAppState(StrEnum):
    """What the dashboard says about an app the instance was provisioned with."""

    INSTALLING = "installing"  # no row yet, or building or starting
    RUNNING = "running"
    FAILED = "failed"  # the install failed for good, or the app itself is in error
    STOPPED = "stopped"  # installed, not running (stopped, or being removed)


@attr.s(auto_attribs=True, frozen=True)
class SeedApp:
    spec: str  # the config.seed_apps entry: a git URL, or a vendored dirname
    name: str | None  # the installed app's name; None until the install has produced a row
    app_id: str | None
    status: str | None  # the apps table status; None without a row
    install_error: str | None  # from the default-apps sentinel, when the install itself failed

    @property
    def state(self) -> SeedAppState:
        if self.status == "running":
            return SeedAppState.RUNNING
        if self.status == "error" or (self.status is None and self.install_error is not None):
            return SeedAppState.FAILED
        if self.status in ("stopped", "removing"):
            return SeedAppState.STOPPED
        return SeedAppState.INSTALLING


def _repo_url_for(spec: str, config: Config) -> str:
    """The repo_url the default-apps installer records for a spec: the URL itself, or the vendored dir."""
    if "://" in spec:
        return spec
    return f"file://{os.path.join(config.apps_dir, spec)}"


def resolve_seed_apps(config: Config, db: sqlite3.Connection) -> list[SeedApp]:
    """Each configured seed app with whatever the instance knows about it so far: its row once installed, and
    the installer's verdict if the install failed. An entry also listed in default_apps is still a seed app."""
    if not config.seed_apps:
        return []
    outcomes = read_outcomes(config)
    seeds: list[SeedApp] = []
    for spec in dict.fromkeys(config.seed_apps):
        row = db.execute(
            "SELECT app_id, name, status FROM apps WHERE repo_url = ?", (_repo_url_for(spec, config),)
        ).fetchone()
        outcome = outcomes.get(spec)
        seeds.append(
            SeedApp(
                spec=spec,
                name=row["name"] if row else None,
                app_id=row["app_id"] if row else None,
                status=row["status"] if row else None,
                install_error=outcome.error if outcome is not None and outcome.status == "failed" else None,
            )
        )
    return seeds
