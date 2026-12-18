import sqlite3

import attr
from litestar import Router
from litestar import get
from litestar.di import NamedDependency
from litestar.response import Template
from litestar.serialization import decode_json
from litestar.serialization import encode_json

from compute_space.config import Config
from compute_space.core import archive_backend
from compute_space.core.auth.auth import read_owner_username
from compute_space.core.identity_store import get_connect_base_url
from compute_space.core.identity_store import get_instance_identity
from compute_space.core.service_interface.provider import ServiceProvider
from compute_space.core.service_interface.services import list_all_service_providers
from compute_space.core.settings_store import get_setting
from compute_space.core.space_name import DEFAULT_SPACE_NAME
from compute_space.core.space_name import SPACE_NAME_KEY
from compute_space.core.theme import AppListLayout
from compute_space.core.theme import Style
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.routes.api.archive_backend import BackendStateResponse
from compute_space.web.routes.api.archive_backend import archive_backend_status
from compute_space.web.routes.api.domains import DomainInfo
from compute_space.web.routes.api.domains import domain_list
from compute_space.web.routes.api.settings import AppAutoUpdateResponse
from compute_space.web.routes.api.settings import AutoUpdateResponse
from compute_space.web.routes.api.settings import app_auto_update_response
from compute_space.web.routes.api.settings import auto_update_response
from compute_space.web.routes.api.system import ApiToken
from compute_space.web.routes.api.system import list_api_tokens


@attr.s(auto_attribs=True, frozen=True)
class SettingsPageData:
    """What the settings page's DB-backed sections would fetch from their APIs, sent with the page so its scripts
    render them before first paint. The S3 metadata dumps need a request to the bucket, so the script fetches those."""

    auto_update: AutoUpdateResponse
    app_auto_update: AppAutoUpdateResponse
    domains: list[DomainInfo]
    tokens: list[ApiToken]
    services: list[ServiceProvider]
    archive_backend: BackendStateResponse


@get("/settings", guards=[require_owner_auth])
async def settings_page(config: NamedDependency[Config], db: NamedDependency[sqlite3.Connection]) -> Template:
    data = SettingsPageData(
        auto_update=auto_update_response(db),
        app_auto_update=app_auto_update_response(db),
        domains=domain_list(config, db),
        tokens=list_api_tokens(db),
        services=list_all_service_providers(db),
        archive_backend=archive_backend_status(config, db, archive_backend.read_state(db), meta_dumps=None),
    )
    return Template(
        template_name="settings.html",
        context={
            "styles": list(Style),
            "app_list_layouts": list(AppListLayout),
            "owner_username": read_owner_username(db),
            "saved_space_name": get_setting(db, SPACE_NAME_KEY),
            "default_space_name": DEFAULT_SPACE_NAME,
            "connect_imbue_available": bool(get_connect_base_url(db)),
            "connect_imbue_connected": get_instance_identity(db, config) is not None,
            "page_data": decode_json(encode_json(data)),
        },
    )


@get("/updating", guards=[require_owner_auth])
async def updating_page() -> Template:
    return Template(template_name="updating.html")


pages_settings_routes = Router(path="/", route_handlers=[settings_page, updating_page])
