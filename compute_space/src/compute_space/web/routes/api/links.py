import sqlite3

import attr
from litestar import Router
from litestar import delete
from litestar import get
from litestar import post
from litestar import put
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.exceptions import ValidationException
from litestar.params import FromPath

from compute_space.core.app_id import is_valid_app_name
from compute_space.core.auth.permissions_v2 import WireGrant
from compute_space.core.service_interface.links import LinkError
from compute_space.core.service_interface.links import create_link
from compute_space.core.service_interface.links import delete_link
from compute_space.core.service_interface.links import find_link
from compute_space.core.service_interface.links import linked_providers
from compute_space.core.service_interface.links import list_links
from compute_space.core.service_interface.links import refresh_links
from compute_space.core.service_interface.links import set_enabled_providers
from compute_space.web.auth.auth import require_owner_auth


@attr.s(auto_attribs=True, frozen=True)
class LinkProviderInfo:
    service_url: str
    app_id: str
    app_name: str
    status: str
    grants: list[WireGrant]
    enabled: bool


@attr.s(auto_attribs=True, frozen=True)
class LinkInfo:
    """A linked instance. Its token is left out: nothing needs to read it back."""

    link_id: str
    name: str
    base_url: str
    error: str | None
    providers: list[LinkProviderInfo]


@attr.s(auto_attribs=True, frozen=True)
class CreateLinkRequest:
    name: str
    url: str
    token: str = attr.ib(repr=False)


@attr.s(auto_attribs=True, frozen=True)
class ProviderChoice:
    service_url: str
    app_id: str


@attr.s(auto_attribs=True, frozen=True)
class SetLinkProvidersRequest:
    enabled: list[ProviderChoice]


def link_infos(db: sqlite3.Connection) -> list[LinkInfo]:
    providers = linked_providers(db)
    return [
        LinkInfo(
            link_id=link.link_id,
            name=link.name,
            base_url=link.base_url,
            error=link.error,
            providers=[
                LinkProviderInfo(
                    service_url=p.remote.service_url,
                    app_id=p.remote.app_id,
                    app_name=p.remote.app_name,
                    status=p.remote.status,
                    grants=p.remote.grants,
                    enabled=p.enabled,
                )
                for p in providers
                if p.link.link_id == link.link_id
            ],
        )
        for link in list_links(db)
    ]


def _link_info(link_id: str, db: sqlite3.Connection) -> LinkInfo:
    info = next((i for i in link_infos(db) if i.link_id == link_id), None)
    if info is None:
        raise NotFoundException(detail="No such link")
    return info


@get("/api/links", guards=[require_owner_auth])
async def links_list(db: NamedDependency[sqlite3.Connection]) -> list[LinkInfo]:
    return link_infos(db)


@post("/api/links", status_code=200, guards=[require_owner_auth], raises=[ValidationException])
async def links_create(data: CreateLinkRequest, db: NamedDependency[sqlite3.Connection]) -> LinkInfo:
    """Link another instance. Its services stay off until they are enabled."""
    name, token = data.name.strip(), data.token.strip()
    if not is_valid_app_name(name):
        raise ValidationException(detail="Name must be lowercase letters, digits and interior hyphens")
    if any(link.name == name for link in list_links(db)):
        raise ValidationException(detail="There is already a link with that name")
    if not token or not token.isascii() or not token.isprintable():
        raise ValidationException(detail="That isn't a valid token")
    try:
        link_id = await create_link(name, data.url.strip(), token, db)
    except LinkError as e:
        raise ValidationException(detail=str(e)) from e
    return _link_info(link_id, db)


@post("/api/links/{link_id:str}/refresh", status_code=200, guards=[require_owner_auth], raises=[NotFoundException])
async def links_refresh(link_id: FromPath[str], db: NamedDependency[sqlite3.Connection]) -> LinkInfo:
    if link := find_link(link_id, db):
        await refresh_links([link], db)
    return _link_info(link_id, db)


@put(
    "/api/links/{link_id:str}/providers",
    guards=[require_owner_auth],
    raises=[NotFoundException, ValidationException],
)
async def links_set_providers(
    link_id: FromPath[str], data: SetLinkProvidersRequest, db: NamedDependency[sqlite3.Connection]
) -> LinkInfo:
    """Choose which of a linked instance's providers apps here may use."""
    _link_info(link_id, db)
    try:
        set_enabled_providers(link_id, [(c.service_url, c.app_id) for c in data.enabled], db)
    except LookupError as e:
        raise ValidationException(detail=str(e)) from e
    return _link_info(link_id, db)


@delete("/api/links/{link_id:str}", guards=[require_owner_auth])
async def links_delete(link_id: FromPath[str], db: NamedDependency[sqlite3.Connection]) -> None:
    delete_link(link_id, db)


api_links_routes = Router(
    path="/", route_handlers=[links_list, links_create, links_refresh, links_set_providers, links_delete]
)
