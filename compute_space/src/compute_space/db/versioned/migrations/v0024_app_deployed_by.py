from compute_space.db.versioned.base import SqlFileMigration


class Migration0024AppDeployedBy(SqlFileMigration):
    version = 24
    sql_file = "v0024_app_deployed_by.sql"
