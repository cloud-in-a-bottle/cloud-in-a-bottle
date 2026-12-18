"""Demo preview of the onboarding states: ``/dashboard?preview=<state>`` renders the dashboard (or the setup
screen) as if the instance were freshly provisioned with Mealie. It only swaps the template context for mock
data; nothing is read from or written to the instance's setup, apps or welcome state beyond the usual reads."""

from typing import Any

from compute_space.core.seed_apps import SeedApp

HOSTED_STATES = ("signup", "configure", "provisioning")
PREVIEW_STATES = (*HOSTED_STATES, "setup", "deploying", "ready", "failed", "none", "dismissed")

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
