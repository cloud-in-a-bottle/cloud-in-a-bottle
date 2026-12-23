"""Grants for the platform service. The router defines and enforces these, so unlike other services' grants it can
read them. A grant that isn't exactly one of these shapes gives nothing."""

import re

import attr

from compute_space.core.auth.permissions_v2 import Grant
from compute_space.core.auth.permissions_v2 import WireGrant
from compute_space.core.auth.permissions_v2 import get_granted_permissions_v2

PLATFORM_SERVICE_URL = "github.com/cloud-in-a-bottle/cloud-in-a-bottle/services/platform"

# Targets of read_apps and manage_apps, besides a single app's id.
ALL_APPS = "all"
OWN_APPS = "own"


def access_app_grant(app_id: str) -> Grant:
    """Act as the owner within one app."""
    return {"capability": "access_app", "app_id": app_id}


def read_apps_grant(target: str) -> Grant:
    """See apps' status and logs."""
    return {"capability": "read_apps", "target": target}


def manage_apps_grant(target: str) -> Grant:
    """Stop, reload, update and remove apps, and everything read_apps gives."""
    return {"capability": "manage_apps", "target": target}


def deploy_grant(repo_url_prefix: str) -> Grant:
    """Install apps from repositories at or under a URL, or from anywhere if it is empty."""
    return {"capability": "deploy", "repo_url_prefix": repo_url_prefix}


READ_SYSTEM_GRANT: Grant = {"capability": "read_system"}


def _parameter(grant: Grant, capability: str, name: str) -> str | None:
    """The value of a grant's one parameter, if the grant is for this capability."""
    if not isinstance(grant, dict) or set(grant) != {"capability", name} or grant["capability"] != capability:
        return None
    value = grant[name]
    return value if isinstance(value, str) else None


def accessible_app_id(service_url: str, grant: Grant) -> str | None:
    """The app this grant opens, if it is an access_app grant."""
    return _parameter(grant, "access_app", "app_id") if service_url == PLATFORM_SERVICE_URL else None


def can_access_app(consumer_id: str, app_id: str) -> bool:
    return any(
        g.scope == "global" and accessible_app_id(PLATFORM_SERVICE_URL, g.grant) == app_id
        for g in get_granted_permissions_v2(consumer_id, PLATFORM_SERVICE_URL)
    )


@attr.s(auto_attribs=True, frozen=True)
class PlatformAccess:
    """What one caller's platform grants let it do."""

    caller_id: str
    grants: list[WireGrant]

    def _targets(self, *capabilities: str) -> set[str]:
        found = (_parameter(g, c, "target") for g in self.grants for c in capabilities)
        return {t for t in found if t is not None}

    def _reaches(self, targets: set[str], app_id: str, deployed_by: str | None) -> bool:
        return ALL_APPS in targets or app_id in targets or (OWN_APPS in targets and deployed_by == self.caller_id)

    def can_read_app(self, app_id: str, deployed_by: str | None) -> bool:
        return self._reaches(self._targets("read_apps", "manage_apps"), app_id, deployed_by)

    def can_manage_app(self, app_id: str, deployed_by: str | None) -> bool:
        return self._reaches(self._targets("manage_apps"), app_id, deployed_by)

    def can_read_any_app(self) -> bool:
        return bool(self._targets("read_apps", "manage_apps"))

    def can_read_every_app(self) -> bool:
        return ALL_APPS in self._targets("read_apps", "manage_apps")

    def can_read_system(self) -> bool:
        return READ_SYSTEM_GRANT in self.grants

    def can_deploy(self, repo_url: str) -> bool:
        prefixes = (_parameter(g, "deploy", "repo_url_prefix") for g in self.grants)
        return any(p is not None and _is_under(repo_url, p) for p in prefixes)


# Narrower than what the owner may install from. The installer also takes local paths, which would let a caller copy
# the instance's own files into an app, and lenient URLs, which would make a prefix unreliable.
_DEPLOYABLE_REPO_URL = re.compile(
    r"https://[a-z0-9][a-z0-9.-]*(:[0-9]{1,5})?"
    r"(/[A-Za-z0-9_][A-Za-z0-9_.-]*)+"
    r"(@[A-Za-z0-9_][A-Za-z0-9_./+-]*)?"
)


def is_deployable_repo_url(repo_url: str) -> bool:
    return _DEPLOYABLE_REPO_URL.fullmatch(repo_url) is not None


def _is_under(repo_url: str, prefix: str) -> bool:
    """Whether a deployable URL is ``prefix`` itself (at any ref) or a path below it."""
    if prefix == "":
        return True
    base = prefix.rstrip("/")
    return repo_url == base or repo_url.startswith((base + "/", base + "@"))


def describe_platform_grant(service_url: str, grant: Grant, app_names: dict[str, str]) -> str | None:
    """What the grant lets its holder do, to follow "this lets it", or None if this isn't a platform grant."""
    if service_url != PLATFORM_SERVICE_URL:
        return None

    def apps(target: str) -> str:
        if target == ALL_APPS:
            return "every app"
        return "the apps it deployed" if target == OWN_APPS else f"the app {app_names.get(target, target)}"

    if (app_id := _parameter(grant, "access_app", "app_id")) is not None:
        return f"use the app {app_names.get(app_id, app_id)} as if it were you, with full access to everything in it"
    if (target := _parameter(grant, "read_apps", "target")) is not None:
        return f"see the status and logs of {apps(target)}"
    if (target := _parameter(grant, "manage_apps", "target")) is not None:
        return f"stop, reload, update and remove {apps(target)}, including deleting data, and see logs"
    if (prefix := _parameter(grant, "deploy", "repo_url_prefix")) is not None:
        return f"install new apps from {prefix or 'any repository'}, and give them any permission it has itself"
    if grant == READ_SYSTEM_GRANT:
        return "see the instance's version, storage, open ports and logs"
    return "do nothing, because the platform doesn't recognise this permission"
