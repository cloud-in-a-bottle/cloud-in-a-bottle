from compute_space.db.versioned.base import SqlFileMigration


class Migration0021AppAutoUpdateOffForExisting(SqlFileMigration):
    version = 21
    sql_file = "v0021_app_auto_update_off_for_existing.sql"
