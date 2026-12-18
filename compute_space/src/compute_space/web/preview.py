"""Demo preview of the onboarding states: ``/dashboard?preview=<state>`` renders the dashboard (or the setup
screen) as if the instance were freshly provisioned with Mealie. It only swaps the template context for mock
data; nothing is read from or written to the instance's setup, apps or welcome state beyond the usual reads.

``&view=original`` draws the dashboard and setup states as PR #541 (4d8e635c) did, for comparison: the
templates/preview_original and static/preview_original copies of that commit's changed files stand in for the
current ones."""

import functools
import sqlite3
from typing import Any

from jinja2 import ChoiceLoader
from jinja2 import Environment
from jinja2 import FileSystemLoader
from litestar import Request
from litestar import Response
from litestar.enums import MediaType
from litestar.plugins.jinja import JinjaTemplateEngine

from compute_space.core.auth.auth import read_owner_username
from compute_space.core.domains import primary_domain_or_none
from compute_space.core.seed_apps import SeedApp
from compute_space.web.helpers.static import STATIC_DIR
from compute_space.web.helpers.static import WEB_DIR
from compute_space.web.helpers.static import make_static_url

PREVIEW_STATES = ("setup", "deploying", "ready", "failed", "none", "dismissed")

MEALIE_REPO = "https://github.com/cloud-in-a-bottle/bottled-mealie"
_MEALIE_ID = "previewmeali"

# The default apps a fresh instance installs (Config.default_apps), by manifest name.
_DEFAULT_APPS = ["backup", "bottle-community-chat", "catalog", "filestash", "oauth-provider", "secrets"]


def _app(app_id: str, name: str, status: str = "running") -> dict[str, Any]:
    return {"app_id": app_id, "name": name, "manifest_name": name, "status": status}


def preview_context(state: str) -> dict[str, Any]:
    """The dashboard template context for one preview state."""
    defaults = [_app(f"previewdef{i:02d}", name) for i, name in enumerate(_DEFAULT_APPS)]
    mealie_status = {"deploying": "building", "failed": "error"}.get(state, "running")
    own = [] if state == "none" else [_app(_MEALIE_ID, "mealie", mealie_status)]
    seed_state = {"deploying": "building", "failed": "error"}.get(state, "running")
    seeds = (
        []
        if state in ("none", "dismissed")
        else [SeedApp(spec=MEALIE_REPO, name="mealie", app_id=_MEALIE_ID, status=seed_state, install_error=None)]
    )
    return {
        "apps": sorted(own + defaults, key=lambda a: str(a["name"])),
        "own_apps": own,
        "default_apps": defaults,
        "catalog_installed": True,
        "catalog_app_name": "catalog",
        "welcome_dismissed": state == "dismissed",
        "seed_apps": seeds,
        "preview": state,
    }


_static_url = make_static_url(STATIC_DIR)


def _original_static_url(filename: str) -> str:
    copy = f"preview_original/{filename}"
    return _static_url(copy if (STATIC_DIR / copy).is_file() else filename)


@functools.cache
def _original_env(env: Environment) -> Environment:
    assert env.loader is not None
    original = env.overlay(loader=ChoiceLoader([FileSystemLoader(WEB_DIR / "templates/preview_original"), env.loader]))
    original.globals = {**env.globals, "static_url": _original_static_url}
    return original


def render_original(
    request: Request[Any, Any, Any], db: sqlite3.Connection, template_name: str, context: dict[str, Any]
) -> Response[str]:
    """``template_name`` as PR #541 rendered it, with the globals its layout.html used."""
    engine = request.app.template_engine
    assert isinstance(engine, JinjaTemplateEngine), f"expected a Jinja engine, got {type(engine)}"
    owner, zone = read_owner_username(db), primary_domain_or_none(db)
    html = (
        _original_env(engine.engine)
        .get_template(template_name)
        .render(
            **context,
            request=request,
            owner_name=lambda: owner,
            zone_name=lambda: zone.name.split(".")[0] if zone else None,
        )
    )
    return Response(html, media_type=MediaType.HTML)
