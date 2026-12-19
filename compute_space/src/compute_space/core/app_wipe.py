import sqlite3
from threading import Thread

from compute_space.config import Config
from compute_space.core import archive_backend
from compute_space.core.app_errors import AppConflictError
from compute_space.core.app_errors import AppUnavailableError
from compute_space.core.apps import App
from compute_space.core.apps import app_container_log_path
from compute_space.core.apps import app_log_path
from compute_space.core.apps import reload_app_background
from compute_space.core.containers import app_container_name
from compute_space.core.containers import append_text_log
from compute_space.core.containers import archive_old_log
from compute_space.core.containers import container_exists
from compute_space.core.containers import log_timestamp
from compute_space.core.containers import stop_app_process
from compute_space.core.containers import stop_container
from compute_space.core.data import wipe_app_data
from compute_space.core.logging import logger


def _archive_unreachable(manifest_raw: str | None, config: Config, db: sqlite3.Connection) -> bool:
    """True when the app gets the archive mount but the mount is down: deleting its archive directory then would
    delete nothing (or only a local shadow of it) and leave the real archive files behind."""
    return archive_backend.manifest_uses_archive(manifest_raw or "") and not archive_backend.is_archive_dir_healthy(
        config, db
    )


def start_wipe_data_restart(app: App, db: sqlite3.Connection, config: Config) -> None:
    """Claim the app as 'building', then wipe its data and restart it in a background thread.

    Raises AppConflictError if the app is being removed or is already building or starting, and AppUnavailableError
    if its archive files can't be reached or the worker thread can't start.
    """
    if app.status == "removing":
        raise AppConflictError("App is being removed")
    if _archive_unreachable(app.manifest_raw, config, db):
        raise AppUnavailableError(
            "Archive backend is not healthy; refusing to wipe an archive-using app's data because its archive files "
            "wouldn't actually be deleted. Restore the archive mount and retry."
        )

    # Atomic claim, as /reload_app does: only one of several concurrent requests flips the row and spawns a worker.
    cursor = db.execute(
        "UPDATE apps SET status = 'building', error_message = NULL "
        "WHERE app_id = ? AND status NOT IN ('building', 'starting', 'removing')",
        (app.app_id,),
    )
    db.commit()
    if cursor.rowcount == 0:
        raise AppConflictError("App is already building, starting or being removed; try again once it settles")

    try:
        Thread(target=wipe_data_restart_background, args=(app.app_id, config), daemon=True).start()
    except Exception as e:
        logger.exception("Could not spawn wipe worker for {}", app.app_id)
        db.execute(
            "UPDATE apps SET status = 'error', error_message = ? WHERE app_id = ?",
            (f"Could not start the wipe: {e}", app.app_id),
        )
        db.commit()
        raise AppUnavailableError("Could not start the wipe worker; try again.") from e


def _stop_app_container(app_row: sqlite3.Row) -> None:
    """Stop and remove the app's container, by the id the row records and by name (as /stop_app does).

    Raises if a container is left afterwards, so data is never deleted under an app that is still running.
    """
    stop_app_process(app_row)
    name = app_container_name(app_row["name"])
    if container_exists(name):
        stop_container(name)
    for container in (app_row["container_id"], name):
        if container and container_exists(container):
            raise RuntimeError(f"container {container} still exists after stopping it; no data was deleted")


def wipe_data_restart_background(app_id: str, config: Config) -> None:
    """Stop the app, delete its permanent, temporary and archive data, then rebuild and start it from its checkout.

    The caller has claimed the row as 'building'. Nothing is deleted unless the app's container is gone and its archive
    files are reachable. Any failure leaves the row in 'error' with the reason.
    """
    db = sqlite3.connect(config.db_path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    try:
        app_row = db.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
        if app_row is None:
            logger.error("wipe_data_restart_background: no app with id {}", app_id)
            return
        app_name = app_row["name"]
        try:
            _stop_app_container(app_row)
            # The stopped container is gone; don't leave status polling asking podman about it.
            db.execute("UPDATE apps SET container_id = NULL WHERE app_id = ?", (app_id,))
            db.commit()

            log_file = app_log_path(app_name, config)
            ts = log_timestamp(log_file)
            archive_old_log(log_file, ts=ts)
            archive_old_log(app_container_log_path(app_name, config), ts=ts)
            append_text_log(log_file, "wiping app data (permanent, temporary and archive) and restarting\n")

            if _archive_unreachable(app_row["manifest_raw"], config, db):
                raise RuntimeError("the archive mount went down, so the app's archive files can't be deleted")
            wipe_app_data(
                app_name,
                config.persistent_data_dir,
                config.temporary_data_dir,
                archive_backend.effective_archive_dir(config, db),
            )
            append_text_log(log_file, "app data wiped; rebuilding\n")
        except Exception as e:
            logger.exception("Failed to wipe data for {}", app_name)
            db.execute(
                "UPDATE apps SET status = 'error', error_message = ? WHERE app_id = ?",
                (f"Wipe data & restart failed: {e}", app_id),
            )
            db.commit()
            return
    finally:
        db.close()

    reload_app_background(app_id, app_row["repo_path"], config)
