"""The demo preview (?preview=<state>) shows each onboarding state and changes nothing on the instance."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from litestar.testing import TestClient

from compute_space.config import Config
from compute_space.config import set_active_config
from compute_space.core.welcome import write_welcome_dismissed
from compute_space.web import preview as preview_module
from compute_space.web.helpers.templates import STANDALONE_JINJA_ENV

from .test_welcome import _build_app
from .test_welcome import _client
from .test_welcome import _insert_app
from .test_welcome import _panel_state
from .test_welcome import _steps
from .test_welcome import cfg  # noqa: F401  (fixture)


def _dump(config: Config) -> list[str]:
    with closing(sqlite3.connect(config.db_path)) as db:
        return [r for r in db.iterdump() if r.startswith(('INSERT INTO "apps"', 'INSERT INTO "settings"'))]


def test_preview_states_render_and_leave_the_instance_alone(cfg: Config) -> None:  # noqa: F811
    _insert_app(cfg, "notes", "https://github.com/example/notes", "running")
    before = _dump(cfg)
    expected = {"deploying": "installing", "ready": "running", "failed": "failed", "none": "none"}
    with _client(cfg) as client:
        for state, panel in expected.items():
            body = client.get(f"/dashboard?preview={state}").text
            assert _panel_state(body) == panel, state
            assert f'data-preview="{state}"' in body
            assert ("mealie" in body) == (state != "none")
            assert 'data-app-name="notes"' not in body  # mock app list, not the instance's
        deploying = client.get("/dashboard?preview=deploying").text
        assert [t for _, t in _steps(deploying)][1] == "Here's Mealie"
        assert "Installing Mealie…" in deploying and 'data-group="default"' in deploying
        failed = client.get("/dashboard?preview=failed").text
        assert 'href="/app_detail/mealie">See more details</a>' in failed
        assert len(_steps(client.get("/dashboard?preview=none").text)) == 4
        dismissed = client.get("/dashboard?preview=dismissed").text
        assert 'id="welcome"' not in dismissed and 'data-app-name="mealie"' in dismissed
        setup = client.get("/dashboard?preview=setup").text
        assert 'id="setup-form"' in setup and 'data-preview="setup"' in setup
        # Inert fields: no inputs for password managers to fill, no validation to block the demo.
        assert "<input" not in setup and "required" not in setup and "novalidate" in setup
        assert setup.count('class="preview-input"') == 3
        real = client.get("/dashboard").text
        assert 'data-app-name="notes"' in real and "preview.js" not in real
    assert _dump(cfg) == before


def test_preview_shows_the_panel_even_after_the_owner_dismissed_it(cfg: Config) -> None:  # noqa: F811
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        write_welcome_dismissed(db)
    with _client(cfg) as client:
        assert 'id="welcome"' not in client.get("/dashboard").text
        assert _panel_state(client.get("/dashboard?preview=ready").text) == "running"


def test_without_preview_the_dashboard_has_no_switcher(cfg: Config) -> None:  # noqa: F811
    with _client(cfg) as client:
        body = client.get("/dashboard").text
        assert "preview.js" not in body and "pv-bar" not in body
        assert 'id="page-config"' in body
        preview = client.get("/?preview=ready")
        assert preview.status_code == 200 and 'data-preview="ready"' in preview.text


def test_unknown_preview_falls_back_to_the_real_dashboard(cfg: Config) -> None:  # noqa: F811
    with _client(cfg) as client:
        assert client.get("/dashboard?preview=bogus").text == client.get("/dashboard").text


def test_preview_requires_the_owner(cfg: Config) -> None:  # noqa: F811
    set_active_config(cfg)
    with TestClient(app=_build_app(cfg)) as client:
        resp = client.get("/dashboard?preview=ready", follow_redirects=False)
    assert resp.status_code in (302, 401, 403)
    assert "mealie" not in resp.text


def test_real_setup_form_keeps_its_password_inputs() -> None:
    html = STANDALONE_JINJA_ENV.get_template("setup.html").render(claim="", username=None, error=None)
    assert 'type="password" id="password" name="password" autocomplete="new-password" required' in html
    assert "novalidate" not in html and "preview-input" not in html and "username-validation.js" in html


def test_hosted_signup_states_are_gone(cfg: Config) -> None:  # noqa: F811
    with _client(cfg) as client:
        real = client.get("/dashboard").text
        for state in ("signup", "configure", "provisioning"):
            assert client.get(f"/dashboard?preview={state}").text == real, state


def test_switcher_offers_the_six_bottle_states_and_no_auto_play() -> None:
    js = (Path(preview_module.__file__).parent / "static/js/preview.js").read_text()
    states = re.search(r"var STATES = \[([^\]]*)\]", js)
    assert states and re.findall(r"'(\w+)'", states.group(1)) == list(preview_module.PREVIEW_STATES)
    assert preview_module.PREVIEW_STATES == ("setup", "deploying", "ready", "failed", "none", "dismissed")
    # Number keys index STATES, so 1-6 are the six states and 7-9 do nothing.
    assert "n >= 1 && n <= STATES.length) location.href = url(STATES[n - 1])" in js
    for gone in ("signup", "configure", "provisioning", "Auto-play", "play", "pv-flow", "sessionStorage"):
        assert gone not in js, gone


def test_switcher_stays_above_the_tour() -> None:
    """The preview pill sits on <body>, the tour inside .layout; the pill's z-index must also beat the tour's."""
    web = Path(preview_module.__file__).parent
    bar = re.search(r"\.pv-bar \{[^}]*z-index: (\d+)", (web / "templates/_components/preview_bar.html").read_text())
    tour = re.search(r"\n\.tour \{[^}]*z-index: (\d+)", (web / "static/css/components.css").read_text())
    assert bar and tour and int(bar.group(1)) > int(tour.group(1))


def _original_panel_state(body: str) -> str | None:
    match = re.search(r'<section class="welcome" id="welcome" data-state="([a-z]+)"', body)
    return match.group(1) if match else None


def test_original_view_renders_pr_541(cfg: Config) -> None:  # noqa: F811
    """``view=original`` is PR #541's onboarding and UI: the banner, the Deploy tab, the flat list, no tour."""
    before = _dump(cfg)
    expected = {"deploying": "installing", "ready": "running", "failed": "failed", "none": "none"}
    with _client(cfg) as client:
        for state in (*expected, "dismissed"):
            body = client.get(f"/dashboard?preview={state}&view=original").text
            assert _original_panel_state(body) == expected.get(state), state
            assert '<h1 class="banner">' in body and 'id="app-list"' in body, state
            assert re.search(r'class="tabs__tab[^"]*" href="/add_app"', body), state
            assert "masthead" not in body and "lockup" not in body and 'class="tour"' not in body, state
            assert "data-group" not in body and "btn--cta" not in body, state
            assert "preview_original/css/components.css" in body and "preview_original/js/welcome.js" in body
            assert f'data-preview="{state}"' in body and """'{"apiAppsUrl": null}'""" in body
        setup = client.get("/dashboard?preview=setup&view=original").text
        assert '<h1 class="banner">' in setup and "lockup" not in setup
        assert "preview_original/css/components.css" in setup and 'data-preview="setup"' in setup
        assert "<input" not in setup and setup.count('class="preview-input"') == 3
        assert client.get("/dashboard?view=original").text == client.get("/dashboard").text
    assert _dump(cfg) == before


def test_new_view_is_the_default(cfg: Config) -> None:  # noqa: F811
    with _client(cfg) as client:
        for state in ("deploying", "ready", "setup"):
            new = client.get(f"/dashboard?preview={state}&view=new").text
            assert new == client.get(f"/dashboard?preview={state}").text, state
            assert "preview_original" not in new and '<h1 class="banner">' not in new, state
        deploying = client.get("/dashboard?preview=deploying").text
        assert _panel_state(deploying) == "installing" and 'class="masthead"' in deploying
        assert 'data-group="default"' in deploying and 'id="app-list"' not in deploying
        assert 'class="lockup"' in client.get("/dashboard?preview=setup").text
