"""Tests for the tab strip (``_components/nav_tabs.html``), the whole navigation on every page.

The strip is the same markup at every width, so these pin its contents and which tab a page marks as current,
plus two template behaviours that live next to it: ``app_url`` reading the arriving domain off the request,
and the app row keeping its links while an app starts.
"""

from __future__ import annotations

import re
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from jinja2 import Environment
from jinja2 import FileSystemLoader
from litestar import Litestar
from litestar.di import Provide
from litestar.plugins.jinja import JinjaTemplateEngine
from litestar.template.config import TemplateConfig
from litestar.testing import TestClient

import compute_space.web.app as web_app
from compute_space.config import Config
from compute_space.config import provide_config
from compute_space.config import set_active_config
from compute_space.core.domains import Domain
from compute_space.db import provide_db
from compute_space.db.connection import init_db
from compute_space.web.app import _template_globals
from compute_space.web.helpers.zone import ZONE_SCOPE_KEY
from compute_space.web.routes.pages.apps import dashboard

from ._litestar_helpers import auth_cookie
from .conftest import _make_test_config

# Every tab, in order, as (label, href) pairs.
TABS = (
    ("Dashboard", "/dashboard"),
    ("Deploy", "/add_app"),
    ("Docs", "/docs/"),
    ("Terminal", "/terminal/"),
    ("System Info", "/system/"),
    ("Settings", "/settings"),
)


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Any]:
    config = _make_test_config(tmp_path, zone_domain="alice-zone.example.com")
    init_db(config.db_path)
    yield config


def _build_dashboard_app(cfg: Any) -> Litestar:
    web_dir = Path(web_app.__file__).resolve().parent
    template_config: TemplateConfig[JinjaTemplateEngine] = TemplateConfig(
        directory=web_dir / "templates",
        engine=JinjaTemplateEngine,
    )

    def _install_globals(app: Litestar) -> None:
        engine = app.template_engine
        if isinstance(engine, JinjaTemplateEngine):
            engine.engine.globals.update(_template_globals(cfg, web_dir / "static"))

    return Litestar(
        route_handlers=[dashboard],
        template_config=template_config,
        dependencies={
            "config": Provide(provide_config, sync_to_thread=False),
            "db": Provide(provide_db),
        },
        on_startup=[_install_globals],
        openapi_config=None,
    )


def _render_dashboard(cfg: Any) -> str:
    set_active_config(cfg)
    cookie = auth_cookie(cfg, username="owner")
    with TestClient(app=_build_dashboard_app(cfg)) as client:
        client.cookies.update(cookie)
        resp = client.get("/dashboard")
    assert resp.status_code == 200
    return resp.text


def _render_tabs(path: str) -> str:
    """The strip as a page at ``path`` renders it."""
    web_dir = Path(web_app.__file__).resolve().parent
    env = Environment(loader=FileSystemLoader(str(web_dir / "templates")), autoescape=True)
    request = types.SimpleNamespace(url=types.SimpleNamespace(path=path))
    return env.from_string(
        '{% from "_components/nav_tabs.html" import nav_tabs with context %}{{ nav_tabs() }}'
    ).render(request=request)


def _tab_links(html: str) -> list[tuple[str, str]]:
    return re.findall(r'<a class="tabs__tab[^"]*" href="([^"]+)"[^>]*>([^<]+)</a>', html)


def _current(html: str) -> list[str]:
    return re.findall(r'<a class="tabs__tab[^"]*" href="[^"]+" aria-current="page">([^<]+)</a>', html)


def test_strip_carries_every_destination_in_order() -> None:
    assert _tab_links(_render_tabs("/settings")) == [(href, label) for label, href in TABS]


def test_tabs_stay_in_the_same_browser_tab() -> None:
    assert "target=" not in _render_tabs("/settings")


@pytest.mark.parametrize(
    ("path", "label"),
    [
        ("/", "Dashboard"),
        ("/dashboard", "Dashboard"),
        ("/app_detail/my-app", "Dashboard"),
        ("/update_review/my-app", "Dashboard"),
        ("/add_app", "Deploy"),
        ("/docs/", "Docs"),
        ("/docs/setup/static_ip", "Docs"),
        ("/terminal/", "Terminal"),
        ("/system/", "System Info"),
        ("/diagnostics/", "System Info"),
        ("/settings", "Settings"),
    ],
)
def test_current_tab_follows_the_page(path: str, label: str) -> None:
    """A page reached from a tab (an app's details from the dashboard, diagnostics from system info) keeps that
    tab current, and only that one."""
    assert _current(_render_tabs(path)) == [label]


def test_unrelated_page_marks_no_tab() -> None:
    assert _current(_render_tabs("/login")) == []


def test_dashboard_renders_the_strip_and_nothing_else_for_nav(cfg: Any) -> None:
    """The dashboard's markup carries the strip, with Dashboard current, and no separate phone menu."""
    body = _render_dashboard(cfg)
    assert _current(body) == ["Dashboard"]
    assert "nav-menu" not in body
    assert "icon-nav" not in body


def test_app_url_carries_origin_from_request_in_context(cfg: Any) -> None:
    """app_url reads the arriving domain + access port off the ``request`` in the Jinja
    context.  Inside an imported macro (app_row) ``request`` is present only because it is
    imported ``{% ... with context %}``; that is what keeps app links on the arriving domain
    and port instead of silently falling back to the primary.
    """
    set_active_config(cfg)
    web_dir = Path(web_app.__file__).resolve().parent
    env = Environment(loader=FileSystemLoader(str(web_dir / "templates")), autoescape=True)
    env.globals.update(_template_globals(cfg, web_dir / "static"))

    # Arrived on a non-default port (SSH tunnel / NAT forward): links carry it.
    request = types.SimpleNamespace(
        scope={ZONE_SCOPE_KEY: Domain("alice-zone.example.com", tls=False)},
        url=types.SimpleNamespace(netloc="alice-zone.example.com:8088"),
    )
    out = env.from_string('{{ app_url("foo") }}').render(request=request)
    assert out == "http://foo.alice-zone.example.com:8088/"

    # No request in context (the pre-seed / macro-without-context case): fall back to the
    # live primary, no port appended.
    out_default = env.from_string('{{ app_url("foo") }}').render()
    assert out_default == "http://foo.alice-zone.example.com/"


@pytest.mark.parametrize("status", ["building", "starting", "running", "stopped", "error", "removing"])
def test_app_row_keeps_launch_and_details_links_during_startup(cfg: Config, status: str) -> None:
    set_active_config(cfg)
    web_dir = Path(web_app.__file__).resolve().parent
    env = Environment(loader=FileSystemLoader(str(web_dir / "templates")), autoescape=True)
    env.globals.update(_template_globals(cfg, web_dir / "static"))
    request = types.SimpleNamespace(
        scope={ZONE_SCOPE_KEY: Domain("alternate.example.com", tls=False)},
        url=types.SimpleNamespace(netloc="alternate.example.com:8088"),
    )
    body = env.from_string(
        '{% from "_components/app_row.html" import app_row with context %}{{ app_row(app) }}'
    ).render(
        app=types.SimpleNamespace(app_id="testappid", name="my-app", manifest_name="my-app", status=status),
        request=request,
    )
    launch = re.search(r'<a class="app-row__name"[^>]*>', body)
    assert launch is not None
    url = "http://my-app.alternate.example.com:8088/"
    assert f'href="{url}"' in launch[0]
    assert 'target="_blank" rel="noopener"' in launch[0]
    assert '<a class="app-row__details" href="/app_detail/my-app">Details</a>' in body
    assert "aria-disabled" not in launch[0]
    assert f'<span class="visually-hidden app-row__status">{status}</span>' in body
