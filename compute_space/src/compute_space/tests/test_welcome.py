"""The dashboard's welcome tour: its cards for each seed-app state, how it goes away, and the API behind that."""

from __future__ import annotations

import html
import re
import sqlite3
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

import compute_space.web.app as web_app
from compute_space.config import Config
from compute_space.config import provide_config
from compute_space.config import set_active_config
from compute_space.core.welcome import read_welcome_dismissed
from compute_space.db import provide_db
from compute_space.db.connection import init_db
from compute_space.web.app import _template_globals
from compute_space.web.routes.api.welcome import dismiss_welcome
from compute_space.web.routes.pages.apps import dashboard

from ._litestar_helpers import auth_cookie
from .conftest import _make_test_config

SEED = "https://github.com/example/photos"


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Config]:
    config = _make_test_config(tmp_path, zone_domain="alice-zone.example.com").evolve(seed_apps=[SEED])
    init_db(config.db_path)
    yield config


def _build_app(cfg: Config) -> Litestar:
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
        route_handlers=[dashboard, dismiss_welcome],
        template_config=template_config,
        dependencies={
            "config": Provide(provide_config, sync_to_thread=False),
            "db": Provide(provide_db),
        },
        on_startup=[_install_globals],
        openapi_config=None,
    )


def _client(cfg: Config) -> TestClient[Litestar]:
    set_active_config(cfg)
    client = TestClient(app=_build_app(cfg))
    client.cookies.update(auth_cookie(cfg, username="owner"))
    return client


def _insert_app(cfg: Config, name: str, repo_url: str | None, status: str) -> None:
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, repo_url, local_port, status)"
            " VALUES (?, ?, '1.0', ?, ?, ?, ?)",
            (f"{name:x>12}"[:12], name, f"/tmp/{name}", repo_url, 19000 + len(name), status),
        )
        db.commit()


def _dashboard(cfg: Config) -> str:
    with _client(cfg) as client:
        resp = client.get("/dashboard")
    assert resp.status_code == 200
    return resp.text


def _panel_state(body: str) -> str | None:
    match = re.search(r'<div class="tour" id="welcome" data-state="([a-z]+)" hidden>', body)
    return match.group(1) if match else None


def _steps(body: str) -> list[tuple[str, str]]:
    """Each tour card's target (``|``-separated, most preferred first; empty for a centered card) and title."""
    return [
        (html.unescape(target), html.unescape(_text(title)))
        for target, title in re.findall(
            r'<section class="tour__step" data-target="([^"]*)"[^>]*>\s*<h2 class="tour__title" id="tour-title-\d+">(.*?)</h2>',
            body,
            re.DOTALL,
        )
    ]


def _preview(cfg: Config, state: str) -> str:
    with _client(cfg) as client:
        resp = client.get(f"/dashboard?preview={state}")
    assert resp.status_code == 200
    return resp.text


def test_the_real_dashboard_has_no_tour_on_this_demo_branch(cfg: Config) -> None:
    _insert_app(cfg, "photos", SEED, "building")
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        assert not read_welcome_dismissed(db)
    body = _dashboard(cfg)
    assert 'id="welcome"' not in body and "tour__" not in body
    assert 'data-app-name="photos"' in body


def _text(body: str) -> str:
    return " ".join(body.split())


def test_tour_walks_from_welcome_to_the_seed_app_and_back_to_its_row(cfg: Config) -> None:
    body = _preview(cfg, "deploying")
    assert _panel_state(body) == "installing"
    assert _steps(body) == [
        ("", "Welcome to your Cloud in a Bottle!"),
        (".app-row[data-app-name='mealie']", "Here's Mealie"),
        (".app-row[data-app-name='catalog']|#new-app-btn", "Discover more"),
        ("#new-app-btn", "Deploy your own apps"),
        (".app-group[data-group='default']|.tabs", "Batteries included"),
        (
            ".app-row[data-app-name='mealie']",
            '<span data-when="running">Mealie is ready to go</span> <span data-when="installing">Mealie is almost'
            ' ready</span> <span data-when="stopped">Mealie is stopped</span>',
        ),
    ]
    text = _text(body)
    assert (
        "This is your own private server at <code>alice-zone.example.com</code>.<br> <strong>Bookmark</strong> "
        "this page to come back to it."
    ) in text
    # Bookmarking is step 1's only action; it moves the tour on.
    assert re.search(
        r'data-tour="skip">Skip tour</button>\s*<button class="btn btn--primary" type="button" '
        r'data-tour="bookmark"\s+data-bottle="/static/img/favicon.svg',
        body,
    )
    assert "Take the tour" not in body
    assert 'Apps you add live here. <span data-when="installing">Mealie is installing right now.</span>' in text
    assert "Mealie is ready to open" not in text
    assert '<span class="tour__progress">1 of 6</span>' in body
    assert re.search(r'data-app-id="previewmeali"\s+data-state="installing"', body)
    assert "Installing Mealie…" in body and "Mealie is ready" in body  # both pill states, CSS picks one
    # The last card finishes on a click of Mealie's row; while it installs there is also "Done".
    assert (
        '<section class="tour__step" data-target=".app-row[data-app-name=&#39;mealie&#39;]" data-finish hidden>'
        in body
    )
    assert re.search(r'data-tour="dismiss" data-when="installing stopped">Done<', body)
    # It has no body copy: a pointer in the cutout taps the row instead.
    last = body[body.index("data-finish") : body.index("data-failed")]
    assert "<p>" not in last
    assert '<svg class="tour__pointer"' in body and '<span class="tour__tap"></span>' in body


def test_tour_follows_the_installed_app(cfg: Config) -> None:
    body = _preview(cfg, "ready")
    assert _panel_state(body) == "running"
    assert re.search(r'data-app-id="previewmeali"\s+data-state="running"', body)
    assert 'data-tour="open"' not in body


def test_failed_install_opens_on_a_failure_card_with_its_details_and_a_way_out(cfg: Config) -> None:
    body = _preview(cfg, "failed")
    assert _panel_state(body) == "failed"
    assert "Mealie couldn't be installed" in body
    assert '<a class="btn btn--primary" href="/app_detail/mealie">See more details</a>' in body
    assert "Retry install" not in body
    assert 'data-failed data-target=".app-row[data-app-name=&#39;mealie&#39;]"' in body
    failed = body[body.index("data-failed") :]
    assert '<button class="tour__skip" type="button" data-tour="skip">Skip tour</button>' in failed


def test_without_seed_apps_the_tour_has_four_cards_ending_with_done(cfg: Config) -> None:
    body = _preview(cfg, "none")
    assert _panel_state(body) == "none"
    assert [title for _, title in _steps(body)] == [
        "Welcome to your Cloud in a Bottle!",
        "Discover more",
        "Deploy your own apps",
        "Batteries included",
    ]
    assert '<span class="tour__progress">1 of 4</span>' in body
    assert "tour-seed" not in body and "data-failed" not in body and "data-finish" not in body
    assert '<button class="btn btn--primary" type="button" data-tour="dismiss">Done</button>' in body


@pytest.mark.parametrize("state", ["deploying", "ready", "failed", "none"])
def test_every_card_can_skip_the_tour(cfg: Config, state: str) -> None:
    body = _preview(cfg, state)
    skips = body.count('data-tour="skip"')
    assert skips == {"deploying": 7, "ready": 7, "failed": 7, "none": 4}[state]


@pytest.mark.parametrize("state", ["deploying", "none"])
def test_catalog_card_previews_apps_and_default_apps_card_has_its_copy(cfg: Config, state: str) -> None:
    body = _preview(cfg, state)
    chips = re.findall(
        r'data-tour="try" data-app="([a-z]+)" aria-pressed="false"\s+aria-label="Add \w+">\+ Add<', body
    )
    assert chips == ["photos", "notes", "passwords"]
    text = _text(body)
    assert "<p>Add more apps from the Catalog in one click. Try a few:</p>" in text
    assert re.search(
        r'<p><strong><svg class="plus-icon".*?</svg>New</strong> deploys from a Git repo, including apps you build '
        r"yourself.</p>",
        text,
    )
    assert "<p>Your instance comes with a few utilities, and we handle updates and maintenance for you.</p>" in text
    assert re.search(r'id="new-app-btn" aria-label="\+ New"><svg class="plus-icon"[^>]*aria-hidden="true"', body)


def test_dismissing_records_the_choice(cfg: Config) -> None:
    with _client(cfg) as client:
        resp = client.post("/api/welcome/dismiss", headers={"origin": "http://testserver.local"})
        assert resp.status_code == 200
        assert resp.json() == {"dismissed": True}
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        assert read_welcome_dismissed(db)


def test_dismiss_requires_the_owner(cfg: Config) -> None:
    set_active_config(cfg)
    with TestClient(app=_build_app(cfg)) as client:
        resp = client.post("/api/welcome/dismiss")
    assert resp.status_code in (302, 401, 403)
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        assert not read_welcome_dismissed(db)


def test_dashboard_no_longer_renders_the_tiles_or_the_welcome_strip(cfg: Config) -> None:
    body: Any = _dashboard(cfg)
    assert "card-grid" not in body
    assert "Browse the catalog" not in body
    assert "welcome-steps" not in body and "data-spotlight" not in body
