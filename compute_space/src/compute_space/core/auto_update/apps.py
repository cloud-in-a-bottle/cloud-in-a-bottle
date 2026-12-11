from __future__ import annotations

import asyncio
import os
from contextlib import closing
from datetime import UTC
from datetime import datetime
from pathlib import Path

from compute_space.config import Config
from compute_space.config import get_config
from compute_space.core import archive_backend
from compute_space.core.app_update_check import UpdateCheckError
from compute_space.core.app_update_check import check_for_update
from compute_space.core.apps import UpdateNeedsApproval
from compute_space.core.apps import UpdateNotApplied
from compute_space.core.apps import app_container_log_path
from compute_space.core.apps import app_log_path
from compute_space.core.apps import app_log_writer
from compute_space.core.apps import reload_app_background
from compute_space.core.apps import roll_back_update
from compute_space.core.apps import stage_update
from compute_space.core.auto_update.app_config import AppAutoUpdateLastRun
from compute_space.core.auto_update.app_config import AppUpdateOutcome
from compute_space.core.auto_update.app_config import AppUpdateResult
from compute_space.core.auto_update.app_config import record_app_last_run
from compute_space.core.containers import archive_old_log
from compute_space.core.containers import log_timestamp
from compute_space.core.containers import stop_app_process
from compute_space.core.git_ops import is_dirty
from compute_space.core.logging import logger
from compute_space.core.oauth import OAuthRequired
from compute_space.core.oauth import get_oauth_token
from compute_space.db import get_db


async def _github_token() -> str:
    """The stored GitHub grant. Raises OAuthRequired if there isn't one: there's nobody here to ask."""
    return await get_oauth_token("github", ["repo"], return_to="/settings")


async def auto_update_app(app_id: str, config: Config) -> AppUpdateResult:
    """Update one app to what its upstream's update would install, unless the update needs the owner's approval. The
    update itself is the one the app's page runs (core/apps.stage_update): a refused or failed update leaves the app
    running its current version; a failed rebuild leaves the app in error just as a failed manual update does. This
    decides which apps to update, and runs them one at a time."""
    with closing(get_db()) as db:
        row = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    name = row["name"]
    repo_path = row["repo_path"]

    def result(outcome: AppUpdateOutcome, detail: str | None = None) -> AppUpdateResult:
        return AppUpdateResult(app_id=app_id, app_name=name, outcome=outcome, detail=detail)

    if not repo_path or not os.path.isdir(os.path.join(repo_path, ".git")):
        return result(AppUpdateOutcome.SKIPPED, "not installed from a git repository")
    # A stopped app stays stopped, and one in error or mid-reload is the owner's to look at.
    if row["status"] != "running":
        return result(AppUpdateOutcome.SKIPPED, f"not running ({row['status']})")
    try:
        if not (await check_for_update(row)).update_available:
            return result(AppUpdateOutcome.UP_TO_DATE)
    except UpdateCheckError as e:
        return result(AppUpdateOutcome.FAILED, f"could not check for updates: {e}")
    # A manual update would discard local edits (it checks out with -f); don't do that unattended.
    if await is_dirty(Path(repo_path)):
        return result(AppUpdateOutcome.SKIPPED, "has local changes")
    with closing(get_db()) as db:
        archive_healthy = archive_backend.is_archive_dir_healthy(config, db)
    if not archive_healthy and archive_backend.manifest_requires_archive(row["manifest_raw"] or ""):
        return result(AppUpdateOutcome.SKIPPED, "needs the archive backend, which is not healthy")

    log = app_log_writer(name, config)
    try:
        log("automatic update")
    except OSError as e:
        return result(AppUpdateOutcome.FAILED, f"could not write update log: {e}")
    try:
        staged = await stage_update(row, config, github_token=_github_token)
    except OAuthRequired:
        return result(
            AppUpdateOutcome.FAILED,
            "git pull failed, and there is no GitHub grant to retry with "
            "(if the repository is private, update the app once by hand to grant GitHub access)",
        )
    except UpdateNeedsApproval as e:
        return result(AppUpdateOutcome.NEEDS_APPROVAL, e.review.describe())
    except UpdateNotApplied as e:
        return result(AppUpdateOutcome.FAILED, str(e))
    if not staged.changed:
        return result(AppUpdateOutcome.UP_TO_DATE)

    # Start the reload's log fresh, as a manual update does; what staging logged goes with the archived one.
    try:
        ts = log_timestamp(app_log_path(name, config))
        archive_old_log(app_log_path(name, config), ts=ts)
        archive_old_log(app_container_log_path(name, config), ts=ts)
        log(f"automatic update {staged.describe()}")
    except OSError as e:
        await roll_back_update(repo_path, staged.pre_sha, log)
        return result(AppUpdateOutcome.FAILED, f"could not write update log: {e}")

    # Claim the reload as the manual path does, so a reload the owner starts meanwhile can't race this one. Only while
    # the app is still running: the owner may have stopped it, or started a reload, since the check above.
    with closing(get_db()) as db:
        claimed = (
            db.execute(
                "UPDATE apps SET status = 'building', container_id = NULL, error_message = NULL "
                "WHERE app_id = ? AND status = 'running'",
                (app_id,),
            ).rowcount
            == 1
        )
        db.commit()
        current = None if claimed else db.execute("SELECT status FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    if not claimed:
        await roll_back_update(repo_path, staged.pre_sha, log)
        return result(AppUpdateOutcome.SKIPPED, f"not running ({current['status'] if current else 'removed'})")

    await asyncio.to_thread(stop_app_process, row)
    # Run in this task rather than a thread of its own, so apps update one at a time.
    await asyncio.to_thread(reload_app_background, app_id, repo_path, config, prepared_image=staged.prepared_image)
    with closing(get_db()) as db:
        after = db.execute("SELECT status, error_message FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    if after["status"] != "running":
        return result(AppUpdateOutcome.FAILED, after["error_message"] or f"{after['status']} after the update")
    return result(AppUpdateOutcome.UPDATED, staged.describe())


async def run_app_auto_updates() -> None:
    """Update every installed app that can be updated without the owner's approval, one at a time, and record each
    app's outcome. One app's failure doesn't stop the others."""
    config = get_config()
    now = datetime.now(UTC)
    with closing(get_db()) as db:
        apps = db.execute("SELECT app_id, name FROM apps ORDER BY name").fetchall()
    results: list[AppUpdateResult] = []
    for app in apps:
        try:
            app_result = await auto_update_app(app["app_id"], config)
        except Exception as e:
            logger.exception("automatic update of {} failed", app["name"])
            app_result = AppUpdateResult(
                app_id=app["app_id"], app_name=app["name"], outcome=AppUpdateOutcome.FAILED, detail=str(e)
            )
        logger.info("automatic app update: {} {} {}", app_result.app_name, app_result.outcome, app_result.detail or "")
        results.append(app_result)
    with closing(get_db()) as db:
        record_app_last_run(db, AppAutoUpdateLastRun(at=now, results=results))
