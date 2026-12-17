import sqlite3

from litestar import Router
from litestar import post
from litestar.di import NamedDependency

from compute_space.core.welcome import write_welcome_dismissed
from compute_space.web.auth.auth import require_owner_auth


@post("/api/welcome/dismiss", status_code=200, guards=[require_owner_auth])
async def dismiss_welcome(db: NamedDependency[sqlite3.Connection]) -> dict[str, bool]:
    write_welcome_dismissed(db)
    return {"dismissed": True}


api_welcome_routes = Router(path="/", route_handlers=[dismiss_welcome])
