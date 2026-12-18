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
        assert [t for _, t in _steps(deploying)][1] == "Here's your Mealie app."
        assert "Installing Mealie…" in deploying and 'data-group="default"' in deploying
        failed = client.get("/dashboard?preview=failed").text
        assert re.search(r'data-tour="retry"\s+href="/app_detail/mealie">Retry install</a>', failed)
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


def test_hosted_preview_states_render_without_form_controls(cfg: Config) -> None:  # noqa: F811
    before = _dump(cfg)
    expected = {
        "signup": "Create your account",
        "configure": "Your space comes with <strong>Mealie</strong>",
        "provisioning": "Provisioning your space",
    }
    with _client(cfg) as client:
        for state, text in expected.items():
            resp = client.get(f"/dashboard?preview={state}")
            assert resp.status_code == 200, state
            assert text in resp.text, state
            assert f'data-preview="{state}"' in resp.text
            assert "<input" not in resp.text and "<textarea" not in resp.text
    assert _dump(cfg) == before


def test_switcher_stays_above_the_tour() -> None:
    """The preview pill sits on <body>, the tour inside .layout; the pill's z-index must also beat the tour's."""
    web = Path(preview_module.__file__).parent
    bar = re.search(r"\.pv-bar \{[^}]*z-index: (\d+)", (web / "templates/_components/preview_bar.html").read_text())
    tour = re.search(r"\n\.tour \{[^}]*z-index: (\d+)", (web / "static/css/components.css").read_text())
    assert bar and tour and int(bar.group(1)) > int(tour.group(1))
