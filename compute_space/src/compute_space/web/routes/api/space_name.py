import sqlite3

import attr
from litestar import Router
from litestar import post
from litestar.di import NamedDependency
from litestar.exceptions import ValidationException

from compute_space.core.space_name import SPACE_NAME_MAX_LEN
from compute_space.core.space_name import write_space_name
from compute_space.web.auth.auth import require_owner_auth


@attr.s(auto_attribs=True, frozen=True)
class SpaceName:
    name: str


@post("/api/settings/space_name", status_code=200, guards=[require_owner_auth], raises=[ValidationException])
async def set_space_name(data: SpaceName, db: NamedDependency[sqlite3.Connection]) -> SpaceName:
    name = data.name.strip()
    if len(name) > SPACE_NAME_MAX_LEN:
        raise ValidationException(
            detail=f"Space name must be at most {SPACE_NAME_MAX_LEN} characters.", extra={"code": "invalid_space_name"}
        )
    write_space_name(db, name)
    return SpaceName(name=name)


api_space_name_routes = Router(path="/", route_handlers=[set_space_name])
