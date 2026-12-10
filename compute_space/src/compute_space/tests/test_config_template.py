"""ansible/templates/config.toml.j2 renders a config the router loads, including the seed_apps and default_apps a
provisioner passes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jinja2
import pytest
import typed_settings

from compute_space.config import DefaultConfig

_TEMPLATES = Path(__file__).resolve().parents[4] / "ansible" / "templates"
SEED = ["https://github.com/cloud-in-a-bottle/bottled-calibre-web", "https://github.com/cloud-in-a-bottle/md-notes"]


def _render(**variables: Any) -> str:
    # The filters ansible provides that this template uses.
    # Escapes HTML/XML templates only: this one renders TOML, which ansible doesn't escape either.
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(_TEMPLATES),
        undefined=jinja2.StrictUndefined,
        autoescape=jinja2.select_autoescape(enabled_extensions=("html", "xml")),
    )
    env.filters["bool"] = lambda value: (
        value if isinstance(value, bool) else str(value).lower() in {"true", "yes", "1"}
    )
    env.filters["to_json"] = json.dumps
    env.filters["from_json"] = json.loads
    base = {"tls": False, "inventory_hostname": "203.0.113.7"}
    return env.get_template("config.toml.j2").render(**base, **variables)


def _load(tmp_path: Path, text: str) -> DefaultConfig:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return typed_settings.load(DefaultConfig, appname="openhost", config_files=[str(path)])


def test_without_seed_apps_the_config_has_none(tmp_path: Path) -> None:
    text = _render()
    assert "seed_apps" not in text
    assert _load(tmp_path, text).seed_apps == []


@pytest.mark.parametrize(
    "value",
    [
        # As `ansible-playbook -e seed_apps=<json>` hands it over (vm-manager's SSH deploy).
        json.dumps(SEED),
        # As a vars file holding a real list hands it over.
        SEED,
    ],
)
def test_seed_apps_reach_the_router_config(tmp_path: Path, value: object) -> None:
    config = _load(tmp_path, _render(seed_apps=value))
    assert config.seed_apps == SEED
    # The built-in defaults stay as they are: seed apps are added, not swapped in.
    assert config.default_apps == DefaultConfig().default_apps


def test_an_empty_seed_list_renders_nothing() -> None:
    assert "seed_apps" not in _render(seed_apps="[]")


def test_without_default_apps_the_built_in_list_stays(tmp_path: Path) -> None:
    text = _render()
    assert "default_apps" not in text
    assert _load(tmp_path, text).default_apps == DefaultConfig().default_apps


@pytest.mark.parametrize("value", [json.dumps(SEED), SEED])
def test_default_apps_replace_the_built_in_list(tmp_path: Path, value: object) -> None:
    assert _load(tmp_path, _render(default_apps=value)).default_apps == SEED


def test_an_empty_default_list_deploys_nothing(tmp_path: Path) -> None:
    assert _load(tmp_path, _render(default_apps="[]")).default_apps == []
