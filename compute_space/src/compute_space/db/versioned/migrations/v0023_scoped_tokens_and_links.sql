-- API tokens limited to chosen services and grants. Unlike api_tokens, these never authenticate as the owner.
-- expires_at is NULL if the token never expires.
CREATE TABLE scoped_tokens (
    token_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The services a scoped token may call at all.
CREATE TABLE token_services (
    token_id TEXT NOT NULL REFERENCES scoped_tokens(token_id) ON DELETE CASCADE,
    service_url TEXT NOT NULL,
    PRIMARY KEY (token_id, service_url)
);

-- The same as permissions_v2, for scoped tokens.
CREATE TABLE token_permissions (
    token_id TEXT NOT NULL REFERENCES scoped_tokens(token_id) ON DELETE CASCADE,
    service_url TEXT NOT NULL,
    grant_payload TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'global' CHECK(scope IN ('global', 'app')),
    provider_app_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (token_id, service_url, grant_payload, scope, provider_app_id)
);

-- Other instances whose services apps here may call. The token is one of theirs, so it can't be hashed.
-- error is why the last refresh failed, or NULL.
CREATE TABLE linked_instances (
    link_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    base_url TEXT NOT NULL,
    token TEXT NOT NULL,
    refreshed_at TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- What each linked instance offers, as of its last refresh. Apps can only use rows the owner enabled.
-- grants is a JSON list of the grants our token holds for the provider.
CREATE TABLE linked_providers (
    link_id TEXT NOT NULL REFERENCES linked_instances(link_id) ON DELETE CASCADE,
    service_url TEXT NOT NULL,
    remote_app_id TEXT NOT NULL,
    app_name TEXT NOT NULL,
    service_version TEXT NOT NULL,
    status TEXT NOT NULL,
    grants TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (link_id, service_url, remote_app_id)
);
