"""Tests for the dashboard/layout heading name.

The top-of-page ``<h1>`` and ``<title>`` show the space name the owner sets in Settings, or "My Cloud in a Bottle"
when none is set. The name is exposed to templates via the ``space_name`` callable installed in
``_template_globals``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.plugins.jinja import JinjaTemplateEngine
from litestar.template.config import TemplateConfig
from litestar.testing import TestClient

from compute_space.config import provide_config
from compute_space.config import set_active_config
from compute_space.core.domains import Domain
from compute_space.core.domains import seed_domains
from compute_space.core.settings_store import set_setting
from compute_space.core.space_name import SPACE_NAME_KEY
from compute_space.db import get_db
from compute_space.db import provide_db
from compute_space.db.connection import init_db
from compute_space.web.app import _template_globals
from compute_space.web.routes.pages.apps import dashboard
from compute_space.web.routes.pages.login import login_get
from compute_space.web.routes.pages.settings import settings_page

from ._litestar_helpers import auth_cookie
from ._litestar_helpers import seed_user
from .conftest import _make_test_config


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Any]:
    config = _make_test_config(tmp_path, zone_domain="alice-zone.example.com")
    init_db(config.db_path)
    yield config


def _build_app(cfg: Any) -> Litestar:
    """A minimal app with the real dashboard, settings and login routes and Jinja globals installed."""
    web_dir = Path(__file__).resolve().parents[1] / "web"
    template_config: TemplateConfig[JinjaTemplateEngine] = TemplateConfig(
        directory=web_dir / "templates",
        engine=JinjaTemplateEngine,
    )

    def _install_globals(app: Litestar) -> None:
        engine = app.template_engine
        if isinstance(engine, JinjaTemplateEngine):
            engine.engine.globals.update(_template_globals(cfg, web_dir / "static"))

    app = Litestar(
        route_handlers=[dashboard, settings_page, login_get],
        template_config=template_config,
        dependencies={
            "config": Provide(provide_config, sync_to_thread=False),
            "db": Provide(provide_db),
        },
        on_startup=[_install_globals],
        openapi_config=None,
    )
    # The dashboard route is guarded by require_owner_auth; tests below provide a
    # real session cookie, so no guard override is needed.
    return app


def _get_pages(cfg: Any) -> tuple[str, str]:
    """The dashboard and settings HTML."""
    with TestClient(app=_build_app(cfg)) as client:
        client.cookies.update(auth_cookie(cfg, username="owner"))
        dashboard_resp = client.get("/dashboard")
        settings_resp = client.get("/settings")
    assert dashboard_resp.status_code == settings_resp.status_code == 200
    return dashboard_resp.text, settings_resp.text


def _store_space_name(name: str) -> None:
    with closing(get_db()) as db:
        set_setting(db, SPACE_NAME_KEY, name)


def test_heading_defaults_to_my_cloud_in_a_bottle(cfg: Any) -> None:
    set_active_config(cfg)
    dashboard_html, settings_html = _get_pages(cfg)
    assert "<title>My Cloud in a Bottle - Dashboard</title>" in dashboard_html
    assert '<h1 class="masthead__name">My Cloud in a Bottle</h1>' in dashboard_html
    assert re.search(r'id="space-name-input"[^>]*placeholder="My Cloud in a Bottle"\s+value=""', settings_html)


def test_heading_shows_custom_space_name_as_typed(cfg: Any) -> None:
    set_active_config(cfg)
    _store_space_name("luke's workshop")
    dashboard_html, settings_html = _get_pages(cfg)
    assert "<title>luke&#39;s workshop - Dashboard</title>" in dashboard_html
    assert '<h1 class="masthead__name">luke&#39;s workshop</h1>' in dashboard_html
    assert 'value="luke&#39;s workshop"' in settings_html


def test_blank_space_name_falls_back_to_default(cfg: Any) -> None:
    set_active_config(cfg)
    _store_space_name("   ")
    assert '<h1 class="masthead__name">My Cloud in a Bottle</h1>' in _get_pages(cfg)[0]


def test_space_name_html_is_escaped(cfg: Any) -> None:
    set_active_config(cfg)
    _store_space_name("<b>Bold</b> & co")
    html = _get_pages(cfg)[0]
    assert "<title>&lt;b&gt;Bold&lt;/b&gt; &amp; co - Dashboard</title>" in html
    assert '<h1 class="masthead__name">&lt;b&gt;Bold&lt;/b&gt; &amp; co</h1>' in html
    assert "<b>Bold" not in html


def test_dashboard_keeps_the_masthead(cfg: Any) -> None:
    set_active_config(cfg)
    dashboard_html, _ = _get_pages(cfg)
    assert '<header class="masthead">' in dashboard_html
    assert "lockup" not in dashboard_html


def test_login_page_shows_lockup_above_panel_without_name_or_link(cfg: Any) -> None:
    """The narrow layout swaps the masthead for the product's lockup above the panel: a logged-out visitor sees
    neither the owner's name nor a link to the dashboard, which would only bounce them back to the login page."""
    set_active_config(cfg)
    seed_user(cfg.db_path, username="alice")

    with TestClient(app=_build_app(cfg)) as client:
        resp = client.get("/login")
    assert resp.status_code == 200
    html = resp.text
    assert "<title>Cloud in a Bottle - Login</title>" in html
    assert "masthead" not in html
    assert '<div class="lockup">' in html
    assert '<img class="lockup__mark" src="/static/img/favicon.svg' in html
    assert '<span class="lockup__wordmark">Cloud in a Bottle</span>' in html
    assert html.index('<div class="lockup">') < html.index('<div class="panel">') < html.index("</form>")
    assert "alice" not in html.lower()
    assert 'href="/dashboard"' not in html
    assert "banner" not in html


def test_settings_renders_logout_button(cfg: Any) -> None:
    """The settings page exposes a Log out control that POSTs to /logout.

    The session cookie is httponly, so logout must round-trip through the
    server; a top-level form POST (samesite=lax) is the correct mechanism.
    """
    set_active_config(cfg)
    cookie = auth_cookie(cfg, username="owner")

    with TestClient(app=_build_app(cfg)) as client:
        client.cookies.update(cookie)
        settings_resp = client.get("/settings")
        dashboard_resp = client.get("/dashboard")
    assert settings_resp.status_code == 200
    assert 'action="/logout"' in settings_resp.text
    assert 'method="post"' in settings_resp.text
    assert "Log out" in settings_resp.text
    # The control lives only on the settings page, not in the shared nav.
    assert "Log out" not in dashboard_resp.text


def test_settings_renders_domains_section(cfg: Any) -> None:
    """The settings page exposes the Domains management UI over /api/domains."""
    set_active_config(cfg)
    cookie = auth_cookie(cfg, username="owner")

    with TestClient(app=_build_app(cfg)) as client:
        client.cookies.update(cookie)
        settings_resp = client.get("/settings")
    assert settings_resp.status_code == 200
    assert ">Domains</h2>" in settings_resp.text
    assert 'onclick="addDomain()"' in settings_resp.text
    assert "Local (HTTP)" in settings_resp.text
    assert "Local mDNS" not in settings_resp.text
    assert "Arrange name resolution for local domains" in settings_resp.text
    assert "<th>Domain</th><th>Scheme</th><th>Type</th>" in settings_resp.text
    assert "js/domains.js" in settings_resp.text


def test_zone_domain_global_reads_live(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path, zone_domain="alice-zone.example.com", seed_primary=False)
    init_db(cfg.db_path)
    set_active_config(cfg)
    globals_ = _template_globals(cfg, Path("static"))
    zone_domain = globals_["zone_domain"]

    # Pre-seed (no primary row) -> empty.
    assert zone_domain() == ""

    with closing(get_db()) as db:
        seed_domains(db, Domain(name="alice-zone.example.com", tls=False), [])

    # A primary seeded after construction is reflected immediately (read live, not cached).
    assert zone_domain() == "alice-zone.example.com"


def test_dashboard_lists_own_apps_before_default_apps(cfg: Any) -> None:
    set_active_config(cfg)
    cookie = auth_cookie(cfg, username="owner")
    catalog = "https://github.com/cloud-in-a-bottle/app-catalog"
    Path(cfg.default_apps_sentinel_path).write_text(json.dumps({catalog: {"status": "ok"}}))
    with closing(get_db()) as db:
        for port, (name, url) in enumerate(
            [("catalog", catalog), ("zebra", "https://github.com/someone/zebra")], 19000
        ):
            db.execute(
                "INSERT INTO apps (app_id, name, version, repo_path, repo_url, local_port) VALUES (?, ?, '0.1', '/x', ?, ?)",
                (name, name, url, port),
            )
        db.commit()

    with TestClient(app=_build_app(cfg)) as client:
        client.cookies.update(cookie)
        html = client.get("/dashboard").text
    own, defaults = html.split(">Default apps</h3>")
    assert ">Added by you</h3>" in own and 'data-app-name="zebra"' in own
    assert 'data-app-name="catalog"' in defaults
