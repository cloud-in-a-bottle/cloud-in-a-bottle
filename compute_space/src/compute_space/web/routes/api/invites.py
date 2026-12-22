import sqlite3
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

import attr
from litestar import Request
from litestar import Router
from litestar import delete
from litestar import get
from litestar import post
from litestar import put
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.exceptions import ValidationException
from litestar.params import FromPath

from compute_space.core.auth.guests import AppGuest
from compute_space.core.auth.guests import app_guests
from compute_space.core.auth.guests import create_invite
from compute_space.core.auth.guests import guest_apps
from compute_space.core.auth.guests import set_app_guests
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.helpers.zone import router_base_url

MAX_INVITE_HOURS = 24 * 365


@attr.s(auto_attribs=True, frozen=True)
class Invite:
    id: int
    name: str
    apps: list[str]
    expires_at: str
    expired: bool


@attr.s(auto_attribs=True, frozen=True)
class Guest:
    user_id: int
    username: str
    apps: list[str]
    created_at: str


@attr.s(auto_attribs=True, frozen=True)
class CreateInviteRequest:
    name: str
    app_ids: list[str]
    expiry_hours: float


@attr.s(auto_attribs=True, frozen=True)
class SetAppGuestsRequest:
    user_ids: list[int]


@attr.s(auto_attribs=True, frozen=True)
class CreatedInvite:
    id: int
    url: str


def _shareable_app_count(db: sqlite3.Connection, app_ids: list[str]) -> int:
    placeholders = ",".join("?" * len(app_ids))
    query = f"SELECT COUNT(*) FROM apps WHERE guest_paths != '[]' AND app_id IN ({placeholders})"
    count: int = db.execute(query, app_ids).fetchone()[0]
    return count


@get("/api/invites", guards=[require_owner_auth])
async def invites_list(db: NamedDependency[sqlite3.Connection]) -> list[Invite]:
    """Invites nobody has used yet. Using one turns it into a guest."""
    now = datetime.now(UTC)
    invites = []
    for row in db.execute("SELECT * FROM invites ORDER BY created_at DESC, id DESC").fetchall():
        apps = db.execute(
            "SELECT name FROM apps WHERE app_id IN (SELECT value FROM json_each(?)) ORDER BY name", (row["app_ids"],)
        )
        invites.append(
            Invite(
                id=row["id"],
                name=row["name"],
                apps=[a["name"] for a in apps],
                expires_at=row["expires_at"],
                expired=datetime.fromisoformat(row["expires_at"]) <= now,
            )
        )
    return invites


@post("/api/invites", status_code=200, guards=[require_owner_auth], raises=[ValidationException])
async def invites_create(
    request: Request[Any, Any, Any], data: CreateInviteRequest, db: NamedDependency[sqlite3.Connection]
) -> CreatedInvite:
    app_ids = sorted(set(data.app_ids))
    if not app_ids:
        raise ValidationException(detail="Choose at least one app")
    if _shareable_app_count(db, app_ids) != len(app_ids):
        raise ValidationException(detail="Only apps that declare guest_paths can be shared")
    if not 0 < data.expiry_hours <= MAX_INVITE_HOURS:
        raise ValidationException(detail=f"An invite stays open for more than 0 and at most {MAX_INVITE_HOURS} hours")
    expires_at = datetime.now(UTC) + timedelta(hours=data.expiry_hours)
    invite_id, token = create_invite(db, data.name.strip() or "Untitled", app_ids, expires_at)
    db.commit()
    return CreatedInvite(id=invite_id, url=f"{router_base_url(request)}/invite/{token}")


@delete("/api/invites/{invite_id:int}", guards=[require_owner_auth])
async def invites_delete(invite_id: FromPath[int], db: NamedDependency[sqlite3.Connection]) -> None:
    db.execute("DELETE FROM invites WHERE id = ?", (invite_id,))
    db.commit()


@get("/api/guests", guards=[require_owner_auth])
async def guests_list(db: NamedDependency[sqlite3.Connection]) -> list[Guest]:
    rows = db.execute("SELECT user_id, username, created_at FROM users WHERE role = 'guest' ORDER BY username")
    return [
        Guest(
            user_id=r["user_id"],
            username=r["username"],
            apps=[a.name for a in guest_apps(db, r["user_id"])],
            created_at=r["created_at"],
        )
        for r in rows.fetchall()
    ]


@delete("/api/guests/{user_id:int}", guards=[require_owner_auth])
async def guests_delete(user_id: FromPath[int], db: NamedDependency[sqlite3.Connection]) -> None:
    db.execute("DELETE FROM users WHERE user_id = ? AND role = 'guest'", (user_id,))
    db.commit()


@put("/api/apps/{app_id:str}/guests", guards=[require_owner_auth], raises=[ValidationException, NotFoundException])
async def app_guests_set(
    app_id: FromPath[str], data: SetAppGuestsRequest, db: NamedDependency[sqlite3.Connection]
) -> list[AppGuest]:
    """Set which guests this app is shared with."""
    row = db.execute("SELECT guest_paths FROM apps WHERE app_id = ?", (app_id,)).fetchone()
    if row is None:
        raise NotFoundException(detail="App not found")
    if row["guest_paths"] == "[]":
        raise ValidationException(detail="Only apps that declare guest_paths can be shared")
    user_ids = sorted(set(data.user_ids))
    placeholders = ",".join("?" * len(user_ids))
    query = f"SELECT COUNT(*) FROM users WHERE role = 'guest' AND user_id IN ({placeholders})"
    if user_ids and db.execute(query, user_ids).fetchone()[0] != len(user_ids):
        raise ValidationException(detail="Unknown guest")
    set_app_guests(db, app_id, user_ids)
    db.commit()
    return app_guests(db, app_id)


api_invites_routes = Router(
    path="/",
    route_handlers=[invites_list, invites_create, invites_delete, guests_list, guests_delete, app_guests_set],
)
