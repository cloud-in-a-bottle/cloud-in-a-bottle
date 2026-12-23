from compute_space.db.versioned.base import SqlFileMigration


class Migration0023ScopedTokensAndLinks(SqlFileMigration):
    version = 23
    sql_file = "v0023_scoped_tokens_and_links.sql"
