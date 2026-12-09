from compute_space.db.versioned.base import SqlFileMigration


class Migration0021GuestInvites(SqlFileMigration):
    version = 21
    sql_file = "v0021_guest_invites.sql"
