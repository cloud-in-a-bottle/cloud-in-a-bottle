-- Invite links, the guests who sign up through them, and the routes each app opens to guests.
ALTER TABLE apps ADD COLUMN guest_paths TEXT NOT NULL DEFAULT '[]';

-- One link per guest. Signing up through it creates the guest with the invite's apps (a JSON list of app ids) and
-- deletes the invite.
CREATE TABLE invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    app_ids TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'guest'));
-- Every existing user is the owner. Sign-in only ever used the first row, so any extra row from a racing setup is
-- unreachable; drop it so the one-owner index holds.
DELETE FROM users WHERE user_id > (SELECT MIN(user_id) FROM users);
CREATE UNIQUE INDEX users_one_owner ON users(role) WHERE role = 'owner';

-- The apps each guest may use.
CREATE TABLE guest_apps (
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    app_id TEXT NOT NULL REFERENCES apps(app_id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, app_id)
);
