import json
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from litestar import Request
from litestar import Response
from litestar import Router
from litestar import get
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.exceptions import ValidationException
from litestar.params import FromPath
from litestar.params import FromQuery
from litestar.response import Template

from compute_space.config import Config
from compute_space.core.app_id import is_valid_app_name
from compute_space.core.apps import deserialize_links
from compute_space.core.auth.permissions_v2 import get_all_permissions_v2
from compute_space.core.default_apps import default_app_ids
from compute_space.core.domains import Domain
from compute_space.core.domains import host_with_request_port
from compute_space.core.git_ops import get_branch_name
from compute_space.core.git_ops import get_head_sha
from compute_space.core.git_ops import get_remote_url
from compute_space.core.git_ops import parse_repo_url
from compute_space.core.logging import logger
from compute_space.core.manifest import manifest_ungranted_permissions_v2
from compute_space.core.manifest import parse_manifest_from_string
from compute_space.core.seed_apps import resolve_seed_apps
from compute_space.core.service_interface.provider import ProviderUnavailable
from compute_space.core.service_interface.resolve import resolve_provider
from compute_space.core.welcome import read_welcome_dismissed
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.helpers.zone import zone_for_request
from compute_space.web.preview import PREVIEW_STATES
from compute_space.web.preview import preview_context
from compute_space.web.preview import render_original

EDIT_APP_SERVICE_URL = "github.com/cloud-in-a-bottle/claude-code-container/services/open-workspace"
EDIT_APP_VERSION_SPEC = "<1.0"

# The app catalog ships as a default app (see Config.default_apps); the Deploy
# page links to it when installed and offers to install it otherwise.
CATALOG_APP_NAME = "catalog"
CATALOG_REPO_URL = "https://github.com/cloud-in-a-bottle/app-catalog"


@get(["/", "/dashboard"], guards=[require_owner_auth])
async def dashboard(
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
    request: Request[Any, Any, Any],
    preview: FromQuery[str | None] = None,
    view: FromQuery[str | None] = None,
) -> Template | Response[str]:
    # Demo preview: mock onboarding states, rendered without touching the instance (see web/preview.py).
    if preview in PREVIEW_STATES:
        if preview == "setup":
            template, context = "setup.html", {"claim": "", "preview": "setup"}
        else:
            template, context = "dashboard.html", preview_context(preview)
        if view == "original":
            return render_original(request, db, template, context)
        return Template(template_name=template, context=context)
    apps_list = db.execute("SELECT * FROM apps ORDER BY name").fetchall()
    default_ids = default_app_ids(config, apps_list)
    catalog_installed = db.execute("SELECT 1 FROM apps WHERE name = ?", (CATALOG_APP_NAME,)).fetchone() is not None
    # The welcome panel: shown until the owner dismisses it, with the apps the instance was provisioned with.
    welcome_dismissed = read_welcome_dismissed(db)
    seed_apps = [] if welcome_dismissed else resolve_seed_apps(config, db)
    return Template(
        template_name="dashboard.html",
        context={
            "apps": apps_list,
            "own_apps": [app for app in apps_list if app["app_id"] not in default_ids],
            "default_apps": [app for app in apps_list if app["app_id"] in default_ids],
            "catalog_installed": catalog_installed,
            "catalog_app_name": CATALOG_APP_NAME,
            "welcome_dismissed": welcome_dismissed,
            "seed_apps": seed_apps,
        },
    )


@get(
    "/app_detail/{app_name:str}",
    guards=[require_owner_auth],
    raises=[ValidationException, NotFoundException],
)
async def app_detail(
    request: Request[Any, Any, Any],
    app_name: FromPath[str],
    db: NamedDependency[sqlite3.Connection],
    config: NamedDependency[Config],
    next: FromQuery[str] = "",
) -> Template:
    if not is_valid_app_name(app_name):
        raise ValidationException(detail="Invalid app name")
    app_row = db.execute("SELECT * FROM apps WHERE name = ?", (app_name,)).fetchone()
    if not app_row:
        raise NotFoundException(detail="App not found")
    app_id = app_row["app_id"]
    databases = db.execute("SELECT * FROM app_databases WHERE app_id = ?", (app_id,)).fetchall()
    port_mappings = db.execute(
        "SELECT label, container_port, host_port FROM app_port_mappings WHERE app_id = ? ORDER BY label",
        (app_id,),
    ).fetchall()
    services_provided = db.execute(
        "SELECT service_url, service_version FROM service_providers_v2 WHERE app_id = ? ORDER BY service_url",
        (app_id,),
    ).fetchall()
    # Logs are streamed to the page over a WebSocket (see /app_logs_stream), so
    # the initial render no longer reads the whole (possibly huge) log up front.

    # User-facing links the app advertised in its manifest's [[links]].
    links = deserialize_links(app_row["links"])

    # Permissions: granted + manifest-declared but not yet granted. The
    # ungranted diff uses the same shared helper the update/reload gate uses,
    # so the "needs approval" set the owner sees here matches what an update
    # would refuse to apply.
    granted_records = get_all_permissions_v2(consumer_app_id=app_id)
    granted_perms = [
        {"service_url": p.service_url, "grant": p.grant, "scope": p.scope, "provider_app_id": p.provider_app_id}
        for p in granted_records
    ]
    ungranted_perms: list[dict[str, object]] = []
    manifest_raw = app_row["manifest_raw"]
    if manifest_raw:
        try:
            manifest = parse_manifest_from_string(manifest_raw)
            shortname_by_service = {c.service: c.shortname for c in manifest.consumes_services_v2}
            for pg in manifest_ungranted_permissions_v2(manifest, granted_records):
                ungranted_perms.append(
                    {
                        "service_url": pg.service_url,
                        "grant": pg.grant,
                        "shortname": shortname_by_service.get(pg.service_url, ""),
                    }
                )
        except Exception:
            logger.opt(exception=True).warning("Failed to parse manifest for permission display (app {})", app_id)

    edit_app = await _resolve_edit_app(
        app_row["repo_url"], app_row["repo_path"], db, config, zone_for_request(request), request.url.netloc
    )
    default_branch = await _tracked_default_branch(app_row["repo_url"], app_row["repo_path"])

    return Template(
        template_name="app_detail.html",
        context={
            "app": app_row,
            "public_paths": json.loads(app_row["public_paths"] or "[]"),
            "links": links,
            "databases": databases,
            "port_mappings": port_mappings,
            "services_provided": services_provided,
            "next_url": next,
            "granted_permissions": granted_perms,
            "ungranted_permissions": ungranted_perms,
            "edit_app": edit_app,
            "default_branch": default_branch,
        },
    )


async def _tracked_default_branch(repo_url: str | None, repo_path: str) -> str | None:
    """For an app tracking its repo's default branch (no ``@ref``), the branch its checkout is on, to show next to the
    URL; None otherwise. Reads the local checkout only."""
    if not repo_url or repo_url.startswith("file://") or not (Path(repo_path) / ".git").exists():
        return None
    try:
        _, ref = parse_repo_url(repo_url)
        if ref:
            return None
        return await get_branch_name(Path(repo_path))
    except Exception:
        logger.opt(exception=True).warning("Failed to read the checked-out branch of {}", repo_path)
        return None


async def _resolve_edit_app(
    repo_url: str | None,
    repo_path: str,
    db: sqlite3.Connection,
    config: Config,
    zone: Domain,
    netloc: str,
) -> dict[str, str] | None:
    """Describe an "Edit this app" affordance for the template.

    Returns one of:
      - ``{"mode": "service", "action": ..., "repo": ..., "ref": ...}`` — POST to
        a provider of the open-workspace service (see
        github.com/cloud-in-a-bottle/claude-code-container/services/open-workspace).
      - ``{"mode": "repo", "href": ...}`` — fallback link to the repo URL.
      - ``None`` — no actionable URL available.
    """
    if not repo_url:
        return None
    if repo_url.startswith("file://"):
        # Builtin apps live in the openhost checkout itself (file:// to
        # apps/<name>). A browser can't do anything useful with that path and
        # the open-workspace provider can't clone it, so substitute the
        # enclosing openhost repo — the user lands in the openhost checkout at
        # the same commit and can navigate to apps/<name> from there.
        try:
            openhost_remote = await get_remote_url(config.openhost_repo_path)
        except Exception:
            logger.opt(exception=True).warning("Failed to read openhost remote URL for builtin app")
            openhost_remote = None
        if not openhost_remote:
            return None
        repo_url = openhost_remote
        repo_path = str(config.openhost_repo_path)
    try:
        base_url, ref_from_url = parse_repo_url(repo_url)
    except ValueError:
        # Legacy SSH upstream (set_app_remote rejects these now): fall back to a
        # plain link to the raw URL rather than failing the detail page render.
        return {"mode": "repo", "href": repo_url}
    repo_link_fallback = {"mode": "repo", "href": base_url}
    ref = ref_from_url
    if not ref:
        try:
            ref = await get_head_sha(Path(repo_path))
        except Exception:
            logger.opt(exception=True).warning("Failed to read HEAD sha for {}", repo_path)

    try:
        provider = resolve_provider(EDIT_APP_SERVICE_URL, EDIT_APP_VERSION_SPEC, db)
    except ProviderUnavailable:
        return repo_link_fallback

    if not ref:
        return repo_link_fallback

    # Pass repo+ref in the query string too: the Cloud in a Bottle router 302's
    # unauthenticated POSTs to /login, and the post-login redirect comes back
    # as a GET (only 307/308 preserve method), dropping the form body. Query
    # params survive the bounce, and the provider falls back to them.
    qs = urlencode({"repo": base_url, "ref": ref})
    # Build the provider URL on the domain the operator is currently browsing, so the POST
    # stays same-domain (and any login bounce stays on that domain) rather than jumping to
    # the canonical one.
    host = host_with_request_port(f"{provider.app_name}.{zone.name_no_port}", netloc)
    action = f"{zone.scheme}://{host}{provider.endpoint}?{qs}"
    return {"mode": "service", "action": action, "repo": base_url, "ref": ref}


@get("/add_app", guards=[require_owner_auth])
async def add_app(
    db: NamedDependency[sqlite3.Connection], repo: FromQuery[str] = "", next: FromQuery[str] = ""
) -> Template:
    catalog_installed = db.execute("SELECT 1 FROM apps WHERE name = ?", (CATALOG_APP_NAME,)).fetchone() is not None
    return Template(
        template_name="add_app.html",
        context={
            "catalog_installed": catalog_installed,
            "catalog_app_name": CATALOG_APP_NAME,
            "catalog_repo_url": CATALOG_REPO_URL,
            "initial_repo": repo,
            "next_url": next,
        },
    )


@get(
    "/update_review/{app_name:str}",
    guards=[require_owner_auth],
    raises=[ValidationException, NotFoundException],
)
async def update_review(app_name: FromPath[str], db: NamedDependency[sqlite3.Connection]) -> Template:
    """Full-page review of the settings an update changes, mirroring the deploy
    page. The diff itself is produced by the reload gate and handed to this page
    by the browser (sessionStorage); the page validates the app exists."""
    if not is_valid_app_name(app_name):
        raise ValidationException(detail="Invalid app name")
    app_row = db.execute("SELECT app_id, name FROM apps WHERE name = ?", (app_name,)).fetchone()
    if not app_row:
        raise NotFoundException(detail="App not found")
    return Template(
        template_name="update_review.html",
        context={"app": {"app_id": app_row["app_id"], "name": app_row["name"]}},
    )


pages_apps_routes = Router(
    path="/",
    route_handlers=[dashboard, app_detail, add_app, update_review],
)
