-- The id of the app or scoped token that installed this app through the platform service, or NULL if the owner did.
ALTER TABLE apps ADD COLUMN deployed_by TEXT;
