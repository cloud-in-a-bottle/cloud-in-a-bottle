"""V2 permission operations: grant, revoke, query with JSON payloads and scopes."""

import json
import sqlite3
from typing import Any

import attr

from compute_space.core.auth.scoped_tokens import is_token_id
from compute_space.db import get_db

# Grant payloads are JSON-shaped values defined by each service. A grant is
# either an opaque string (e.g. "FULL_ACCESS") or a JSON structure
# (e.g. {"key": "DB_URL"}); top-level numbers are excluded since a bare
# scalar isn't a meaningful grant identity.
type GrantAtom = list[GrantAtom] | dict[str, GrantAtom] | str | int | float | bool
type Grant = list[GrantAtom] | dict[str, GrantAtom] | str
# Grant for request and response types: their decoder does not support recursive types.
type WireGrant = list[Any] | dict[str, Any] | str


@attr.s(auto_attribs=True, frozen=True)
class GrantedPermission:
    grant: Grant
    scope: str
    provider_app_id: str | None


@attr.s(auto_attribs=True, frozen=True)
class PermissionRecord:
    consumer_app_id: str
    service_url: str
    grant: Grant
    scope: str
    provider_app_id: str | None


def _table_and_id_column(consumer_id: str) -> tuple[str, str]:
    """Apps and scoped tokens hold the same kind of grants, in separate tables so each cascades with its owner."""
    return ("token_permissions", "token_id") if is_token_id(consumer_id) else ("permissions_v2", "consumer_app_id")


def get_granted_permissions_v2(
    consumer_app_id: str,
    service_url: str,
) -> list[GrantedPermission]:
    """Return all grant objects for a consumer+service pair."""
    db = get_db()
    table, id_column = _table_and_id_column(consumer_app_id)
    rows = db.execute(
        f"""SELECT grant_payload, scope, provider_app_id
           FROM {table}
           WHERE {id_column} = ? AND service_url = ?""",
        (consumer_app_id, service_url),
    ).fetchall()
    return [
        GrantedPermission(
            grant=json.loads(row["grant_payload"]),
            scope=row["scope"],
            provider_app_id=row["provider_app_id"] or None,
        )
        for row in rows
    ]


def grant_permission_v2(
    consumer_app_id: str,
    service_url: str,
    grant_payload: Grant,
    scope: str = "global",
    provider_app_id: str | None = None,
) -> None:
    """Grant a permission. Idempotent."""
    db = get_db()
    insert_permission(db, consumer_app_id, service_url, grant_payload, scope, provider_app_id)
    db.commit()


def insert_permission(
    db: sqlite3.Connection,
    consumer_id: str,
    service_url: str,
    grant_payload: Grant,
    scope: str = "global",
    provider_app_id: str | None = None,
) -> None:
    """Grant a permission within the caller's transaction. Idempotent."""
    table, id_column = _table_and_id_column(consumer_id)
    db.execute(
        f"""INSERT OR IGNORE INTO {table}
           ({id_column}, service_url, grant_payload, scope, provider_app_id)
           VALUES (?, ?, ?, ?, ?)""",
        (consumer_id, service_url, json.dumps(grant_payload, sort_keys=True), scope, provider_app_id or ""),
    )


def revoke_permission_v2(
    consumer_app_id: str,
    service_url: str,
    grant_payload: Grant,
    scope: str = "global",
    provider_app_id: str | None = None,
) -> bool:
    """Revoke a permission. Returns True if a row was deleted, False if not found."""
    db = get_db()
    payload_json = json.dumps(grant_payload, sort_keys=True)
    table, id_column = _table_and_id_column(consumer_app_id)
    cursor = db.execute(
        f"""DELETE FROM {table}
           WHERE {id_column} = ? AND service_url = ? AND grant_payload = ? AND scope = ? AND provider_app_id = ?""",
        (consumer_app_id, service_url, payload_json, scope, provider_app_id or ""),
    )
    db.commit()
    return cursor.rowcount > 0


def get_all_permissions_v2(
    consumer_app_id: str | None = None,
) -> list[PermissionRecord]:
    """Return all v2 permissions of apps and scoped tokens, optionally filtered by consumer."""
    rows = (
        get_db()
        .execute(
            """SELECT * FROM (
               SELECT consumer_app_id, service_url, grant_payload, scope, provider_app_id FROM permissions_v2
               UNION ALL
               SELECT token_id, service_url, grant_payload, scope, provider_app_id FROM token_permissions
           )
           WHERE ?1 IS NULL OR consumer_app_id = ?1
           ORDER BY consumer_app_id, service_url""",
            (consumer_app_id or None,),
        )
        .fetchall()
    )
    return [
        PermissionRecord(
            consumer_app_id=row["consumer_app_id"],
            service_url=row["service_url"],
            grant=json.loads(row["grant_payload"]),
            scope=row["scope"],
            provider_app_id=row["provider_app_id"] or None,
        )
        for row in rows
    ]
