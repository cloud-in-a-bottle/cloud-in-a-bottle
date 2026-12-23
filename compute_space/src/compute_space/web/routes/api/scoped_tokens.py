import sqlite3
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import attr
from litestar import Router
from litestar import delete
from litestar import get
from litestar import post
from litestar.di import NamedDependency
from litestar.exceptions import ValidationException
from litestar.params import FromPath

from compute_space.core.auth.permissions_v2 import WireGrant
from compute_space.core.auth.permissions_v2 import get_all_permissions_v2
from compute_space.core.auth.permissions_v2 import insert_permission
from compute_space.core.auth.platform_grants import ALL_APPS
from compute_space.core.auth.platform_grants import OWN_APPS
from compute_space.core.auth.platform_grants import PLATFORM_SERVICE_URL
from compute_space.core.auth.platform_grants import READ_SYSTEM_GRANT
from compute_space.core.auth.platform_grants import access_app_grant
from compute_space.core.auth.platform_grants import accessible_app_id
from compute_space.core.auth.platform_grants import deploy_grant
from compute_space.core.auth.platform_grants import manage_apps_grant
from compute_space.core.auth.platform_grants import read_apps_grant
from compute_space.core.auth.scoped_tokens import create_scoped_token
from compute_space.core.auth.scoped_tokens import list_scoped_tokens
from compute_space.web.auth.auth import require_owner_auth


@attr.s(auto_attribs=True, frozen=True)
class TokenGrant:
    service_url: str
    grant: WireGrant
    scope: str
    provider_app_id: str | None


@attr.s(auto_attribs=True, frozen=True)
class ScopedTokenInfo:
    token_id: str
    name: str
    services: list[str]
    grants: list[TokenGrant]
    # Names of the apps it can use as the owner.
    apps: list[str]
    expires_at: str | None
    created_at: str
    expired: bool


@attr.s(auto_attribs=True, frozen=True)
class ServiceAccessRequest:
    """Access to one service. Without grants the token can call it, and the provider asks for what it needs."""

    service_url: str
    grants: list[WireGrant] = attr.Factory(list)


@attr.s(auto_attribs=True, frozen=True)
class CreateScopedTokenRequest:
    name: str
    services: list[ServiceAccessRequest] = attr.Factory(list)
    # Apps it can use as the owner.
    app_ids: list[str] = attr.Factory(list)
    # None: never expires.
    expiry_hours: float | None = None


@attr.s(auto_attribs=True, frozen=True)
class CreatedScopedToken:
    token_id: str
    token: str


@attr.s(auto_attribs=True, frozen=True)
class KnownGrant:
    service_url: str
    grant: WireGrant


def known_grants() -> list[KnownGrant]:
    """The platform's own grants and the distinct global ones in use, to offer when choosing a new token's grants."""
    found = [
        KnownGrant(PLATFORM_SERVICE_URL, grant)
        for grant in (
            READ_SYSTEM_GRANT,
            read_apps_grant(ALL_APPS),
            manage_apps_grant(OWN_APPS),
            manage_apps_grant(ALL_APPS),
            deploy_grant(""),
        )
    ]
    for p in get_all_permissions_v2():
        known = KnownGrant(p.service_url, p.grant)
        if p.scope == "global" and accessible_app_id(p.service_url, p.grant) is None and known not in found:
            found.append(known)
    return found


def scoped_token_infos(db: sqlite3.Connection) -> list[ScopedTokenInfo]:
    app_names = {r["app_id"]: r["name"] for r in db.execute("SELECT app_id, name FROM apps").fetchall()}
    infos = []
    for token in list_scoped_tokens(db):
        permissions = get_all_permissions_v2(token.token_id)
        app_ids = [accessible_app_id(p.service_url, p.grant) for p in permissions]
        infos.append(
            ScopedTokenInfo(
                token_id=token.token_id,
                name=token.name,
                services=token.services,
                grants=[
                    TokenGrant(p.service_url, p.grant, p.scope, p.provider_app_id)
                    for p in permissions
                    if accessible_app_id(p.service_url, p.grant) is None
                ],
                apps=sorted(app_names[a] for a in app_ids if a in app_names),
                expires_at=token.expires_at,
                created_at=token.created_at,
                expired=token.expired,
            )
        )
    return infos


@get("/api/scoped-tokens", guards=[require_owner_auth])
async def scoped_tokens_list(db: NamedDependency[sqlite3.Connection]) -> list[ScopedTokenInfo]:
    return scoped_token_infos(db)


@post("/api/scoped-tokens", status_code=200, guards=[require_owner_auth], raises=[ValidationException])
async def scoped_tokens_create(
    data: CreateScopedTokenRequest, db: NamedDependency[sqlite3.Connection]
) -> CreatedScopedToken:
    if not data.services and not data.app_ids:
        raise ValidationException(detail="Choose at least one service or app")
    if data.expiry_hours is not None and data.expiry_hours <= 0:
        raise ValidationException(detail="Expiry must be positive")
    service_urls = [s.service_url.strip() for s in data.services]
    if not all(service_urls):
        raise ValidationException(detail="Unknown service")
    installed = {r["app_id"] for r in db.execute("SELECT app_id FROM apps").fetchall()}
    if not installed.issuperset(data.app_ids):
        raise ValidationException(detail="Unknown app")

    try:
        expires_at = datetime.now(UTC) + timedelta(hours=data.expiry_hours) if data.expiry_hours is not None else None
    except OverflowError as e:
        raise ValidationException(detail="Expiry is too far away") from e
    try:
        token_id, token = create_scoped_token(db, data.name.strip(), service_urls, expires_at)
    except ValueError as e:
        raise ValidationException(detail=str(e)) from e
    except sqlite3.IntegrityError as e:
        db.rollback()
        raise ValidationException(detail="There is already a token with that name") from e
    for service_url, service in zip(service_urls, data.services, strict=True):
        for grant in service.grants:
            insert_permission(db, token_id, service_url, grant)
    for app_id in data.app_ids:
        insert_permission(db, token_id, PLATFORM_SERVICE_URL, access_app_grant(app_id))
    db.commit()
    return CreatedScopedToken(token_id=token_id, token=token)


@delete("/api/scoped-tokens/{token_id:str}", guards=[require_owner_auth])
async def scoped_tokens_delete(token_id: FromPath[str], db: NamedDependency[sqlite3.Connection]) -> None:
    db.execute("DELETE FROM scoped_tokens WHERE token_id = ?", (token_id,))
    db.commit()


api_scoped_tokens_routes = Router(
    path="/", route_handlers=[scoped_tokens_list, scoped_tokens_create, scoped_tokens_delete]
)
