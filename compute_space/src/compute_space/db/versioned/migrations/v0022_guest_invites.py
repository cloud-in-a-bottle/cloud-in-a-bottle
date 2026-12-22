from compute_space.db.versioned.base import SqlFileMigration


class Migration0022GuestInvites(SqlFileMigration):
    version = 22
    sql_file = "v0022_guest_invites.sql"
