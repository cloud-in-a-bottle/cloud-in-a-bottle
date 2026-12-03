import sqlite3

import attr
from litestar import Router
from litestar import get
from litestar.di import NamedDependency
from litestar.response import Template

from compute_space.config import Config
from compute_space.core import archive_backend
from compute_space.core.auto_update.app_config import read_app_last_run
from compute_space.core.auto_update.config import read_last_run
from compute_space.core.domains import load_records
from compute_space.core.identity_store import get_connect_base_url
from compute_space.core.identity_store import get_instance_identity
from compute_space.core.service_interface.services import list_all_service_providers
from compute_space.core.theme import AppListLayout
from compute_space.core.theme import Style
from compute_space.web.auth.auth import require_owner_auth


@attr.s(auto_attribs=True, frozen=True)
class AppAutoUpdateLastRunShape:
    needs_approval: int
    failed: int


@attr.s(auto_attribs=True, frozen=True)
class SettingsPageShape:
    """How much the settings page's script-filled sections will hold, read from the DB at render time.

    The template draws skeletons of exactly this size, so the page keeps its layout when the scripts fill them in.
    """

    connect_imbue_available: bool
    connect_imbue_connected: bool
    token_count: int
    # One entry per domain, in the order the API lists them: whether it is the primary.
    domains_primary: list[bool]
    # Sorted, as the services table lists them.
    service_urls: list[str]
    archive_backend: str
    auto_update_has_last_run: bool
    app_auto_update_last_run: AppAutoUpdateLastRunShape | None


def _settings_page_shape(config: Config, db: sqlite3.Connection) -> SettingsPageShape:
    app_last_run = read_app_last_run(db)
    return SettingsPageShape(
        connect_imbue_available=bool(get_connect_base_url(db)),
        connect_imbue_connected=get_instance_identity(db, config) is not None,
        token_count=db.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0],
        domains_primary=[r.is_primary for r in load_records(db)],
        service_urls=sorted({p.service_url for p in list_all_service_providers(db)}),
        archive_backend=archive_backend.read_state(db).backend,
        auto_update_has_last_run=read_last_run(db) is not None,
        app_auto_update_last_run=(
            AppAutoUpdateLastRunShape(
                needs_approval=sum(1 for r in app_last_run.results if r.outcome == "needs_approval"),
                failed=sum(1 for r in app_last_run.results if r.outcome == "failed"),
            )
            if app_last_run
            else None
        ),
    )


@get("/settings", guards=[require_owner_auth])
async def settings_page(config: NamedDependency[Config], db: NamedDependency[sqlite3.Connection]) -> Template:
    return Template(
        template_name="settings.html",
        context={
            "styles": list(Style),
            "app_list_layouts": list(AppListLayout),
            "shape": _settings_page_shape(config, db),
        },
    )


@get("/updating", guards=[require_owner_auth])
async def updating_page() -> Template:
    return Template(template_name="updating.html")


pages_settings_routes = Router(path="/", route_handlers=[settings_page, updating_page])
