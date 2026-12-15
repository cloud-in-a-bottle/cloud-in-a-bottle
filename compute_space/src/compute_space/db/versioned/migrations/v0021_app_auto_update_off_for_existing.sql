-- v21: keep automatic app updates off on instances that predate them being on by default.
--
-- A fresh DB is initialised from schema.sql and skips this, so it has no
-- ``app_auto_update_enabled`` row and gets the default (on). An existing
-- instance keeps what it had: off, unless the owner turned it on in Settings.

INSERT OR IGNORE INTO settings (key, value) VALUES ('app_auto_update_enabled', '0');
