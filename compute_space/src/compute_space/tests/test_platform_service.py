"""The platform service, called through the ordinary service proxy by a scoped token or an app."""

import os
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.testing import TestClient

from compute_space.config import Config
from compute_space.config import provide_config
from compute_space.core.auth.permissions_v2 import Grant
from compute_space.core.auth.permissions_v2 import get_all_permissions_v2
from compute_space.core.auth.permissions_v2 import insert_permission
from compute_space.core.auth.platform_grants import PLATFORM_SERVICE_URL
from compute_space.core.auth.platform_grants import READ_SYSTEM_GRANT
from compute_space.core.auth.platform_grants import PlatformAccess
from compute_space.core.auth.platform_grants import deploy_grant
from compute_space.core.auth.platform_grants import describe_platform_grant
from compute_space.core.auth.platform_grants import is_deployable_repo_url
from compute_space.core.auth.platform_grants import manage_apps_grant
from compute_space.core.auth.platform_grants import read_apps_grant
from compute_space.core.auth.scoped_tokens import create_scoped_token
from compute_space.core.manifest import parse_manifest_from_string
from compute_space.db import provide_db
from compute_space.tests.conftest import _make_test_config
from compute_space.tests.conftest import open_db
from compute_space.web.routes.api import apps as apps_routes
from compute_space.web.routes.api import platform
from compute_space.web.routes.services_v2 import services_v2_routes

NOTES = "NotesApp1111"
MINE = "MineApp11111"
REPO = "https://github.com/acme/tool"
SECRETS = "github.com/org/secrets"
MANIFEST = """
[app]
name = "tool"
version = "1.0"

[runtime.container]
image = "Dockerfile"
port = 8080
{extra}
[[services.v2.consumes]]
service = "github.com/org/secrets"
shortname = "secrets"
version = ">=0"
grants = [{{key = "WANTED"}}]
"""


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return _make_test_config(tmp_path, port=20600)


class Caller:
    def __init__(self, client: TestClient[Litestar], cfg: Config) -> None:
        self.client = client
        self.cfg = cfg
        with closing(open_db(cfg)) as db, db:
            self.id, self.token = create_scoped_token(db, "agent", [PLATFORM_SERVICE_URL], None)
            for i, (app_id, name, deployed_by) in enumerate([(NOTES, "notes", None), (MINE, "mine", self.id)]):
                db.execute(
                    "INSERT INTO apps (app_id, name, version, repo_path, local_port, status, deployed_by)"
                    " VALUES (?, ?, '1.0', '/tmp/none', ?, 'running', ?)",
                    (app_id, name, 19500 + i, deployed_by),
                )

    def grant(self, grant: Grant, service_url: str = PLATFORM_SERVICE_URL) -> None:
        with closing(open_db(self.cfg)) as db, db:
            insert_permission(db, self.id, service_url, grant)

    def call(self, method: str, path: str, json: Any = None, **headers: str) -> Any:
        sent = {
            "X-OpenHost-Authorization": f"Bearer {self.token}",
            "X-OpenHost-Service": PLATFORM_SERVICE_URL,
            **headers,
        }
        return self.client.request(method, f"/api/services/v2/call-by-url{path}", json=json, headers=sent)


@pytest.fixture
def caller(cfg: Config) -> Iterator[Caller]:
    app = Litestar(
        route_handlers=[services_v2_routes],
        dependencies={"config": Provide(provide_config, sync_to_thread=False), "db": Provide(provide_db)},
        openapi_config=None,
    )
    with TestClient(app=app) as client:
        yield Caller(client, cfg)


def _needed(response: Any) -> Any:
    assert response.status_code == 403, response.text
    assert "/approve-permissions-v2?" in response.json()["required_grant"]["grant_url"]
    return response.json()["required_grant"]["grant"]


# ─── Grants ───


@pytest.mark.parametrize(
    "method, path, body, needed",
    [
        ("GET", "/apps", None, read_apps_grant("all")),
        ("GET", f"/apps/{NOTES}", None, read_apps_grant(NOTES)),
        ("GET", f"/apps/{NOTES}/logs", None, read_apps_grant(NOTES)),
        ("POST", f"/apps/{NOTES}/stop", None, manage_apps_grant(NOTES)),
        ("POST", f"/apps/{NOTES}/reload", {}, manage_apps_grant(NOTES)),
        ("POST", f"/apps/{NOTES}/remove", {"keep_data": True}, manage_apps_grant(NOTES)),
        ("POST", "/apps", {"repo_url": REPO + "@v1"}, deploy_grant(REPO)),
        ("GET", "/system", None, READ_SYSTEM_GRANT),
        ("GET", "/system/logs", None, READ_SYSTEM_GRANT),
    ],
)
def test_every_call_needs_a_grant(caller: Caller, method: str, path: str, body: Any, needed: Grant) -> None:
    assert _needed(caller.call(method, path, body)) == needed
    # A client can't supply its own.
    forged = {
        "X-OpenHost-Permissions": '[{"grant": {"capability": "manage_apps", "target": "all"}, "scope": "global"}]'
    }
    assert _needed(caller.call(method, path, body, **forged)) == needed


@pytest.mark.parametrize(
    "grant",
    [
        "manage_apps",
        {"capability": "manage_apps"},
        {"capability": "manage_apps", "target": ["all"]},
        {"capability": "manage_apps", "target": "all", "extra": 1},
        {"capability": "Manage_apps", "target": "all"},
    ],
)
def test_unrecognised_grants_give_nothing(grant: Any) -> None:
    access = PlatformAccess("x", [grant])
    assert not access.can_manage_app(NOTES, None) and not access.can_read_any_app()
    description = describe_platform_grant(PLATFORM_SERVICE_URL, grant, {})
    assert description is not None and description.startswith("do nothing")


def test_app_targets() -> None:
    own = PlatformAccess("me", [manage_apps_grant("own")])
    assert own.can_manage_app(MINE, "me") and own.can_read_app(MINE, "me")
    assert not own.can_manage_app(NOTES, None) and not own.can_manage_app(NOTES, "someone")
    one = PlatformAccess("me", [read_apps_grant(NOTES)])
    assert one.can_read_app(NOTES, None) and not one.can_manage_app(NOTES, None) and not one.can_read_app(MINE, None)
    assert PlatformAccess("me", [manage_apps_grant("all")]).can_manage_app(NOTES, None)


@pytest.mark.parametrize(
    "prefix, url, allowed",
    [
        ("", REPO, True),
        ("https://github.com/acme", REPO, True),
        ("https://github.com/acme/", REPO + "@main", True),
        (REPO, REPO, True),
        (REPO, REPO + "@feature/x", True),
        (REPO, REPO + "-evil", False),
        ("https://github.com/acme", "https://github.com/acme-evil/tool", False),
        ("https://github.com/acme", "https://evil.example/https://github.com/acme/tool", False),
    ],
)
def test_deploy_prefixes(prefix: str, url: str, allowed: bool) -> None:
    assert PlatformAccess("me", [deploy_grant(prefix)]).can_deploy(url) is allowed


@pytest.mark.parametrize(
    "url",
    [
        "file:///home/host/.openhost",
        "/home/host/.openhost",
        "http://github.com/acme/tool",
        "github.com/acme/tool",
        "git@github.com:acme/tool",
        "https://user:pw@github.com/acme/tool",
        "https://github.com/acme/../evil/tool",
        "https://github.com/acme/%2e%2e/evil/tool",
        "https://github.com/acme/tool?x=1",
        "https://github.com/acme/tool@--upload-pack=x",
        "https://github.com/acme/tool\n",
        "https://github.com",
    ],
)
def test_only_plain_https_repos_can_be_deployed(caller: Caller, url: str) -> None:
    assert not is_deployable_repo_url(url)
    caller.grant(deploy_grant(""))
    if not url.endswith("\n"):
        assert caller.call("POST", "/apps", {"repo_url": url}).status_code == 400


# ─── Apps ───


def test_listing_shows_only_apps_in_reach(caller: Caller) -> None:
    caller.grant(manage_apps_grant("own"))
    apps = caller.call("GET", "/apps").json()["apps"]
    assert [(a["name"], a["own"]) for a in apps] == [("mine", True)]
    caller.grant(read_apps_grant("all"))
    assert [a["name"] for a in caller.call("GET", "/apps").json()["apps"]] == ["mine", "notes"]


def test_a_missing_app_looks_like_one_out_of_reach(caller: Caller) -> None:
    caller.grant(read_apps_grant("own"))
    missing = "Missing11111"
    assert _needed(caller.call("GET", f"/apps/{missing}")) == read_apps_grant(missing)
    assert _needed(caller.call("GET", f"/apps/{NOTES}")) == read_apps_grant(NOTES)
    caller.grant(read_apps_grant("all"))
    assert caller.call("GET", f"/apps/{missing}").status_code == 404


def test_reading_does_not_allow_managing(caller: Caller) -> None:
    caller.grant(read_apps_grant("all"))
    assert caller.call("GET", f"/apps/{NOTES}").json()["status"] == "running"
    assert _needed(caller.call("POST", f"/apps/{NOTES}/stop")) == manage_apps_grant(NOTES)


def test_stop_reload_and_remove(caller: Caller, monkeypatch: pytest.MonkeyPatch) -> None:
    caller.grant(manage_apps_grant("own"))
    reloaded: list[str] = []
    removed: list[tuple[str, bool]] = []
    monkeypatch.setattr(apps_routes, "stop_app_process", lambda row: None)
    monkeypatch.setattr(apps_routes, "container_exists", lambda name: False)
    monkeypatch.setattr(apps_routes, "reload_app_background", lambda app_id, *a, **k: reloaded.append(app_id))
    monkeypatch.setattr(apps_routes, "remove_app_background", lambda app_id, keep, cfg: removed.append((app_id, keep)))

    assert caller.call("POST", f"/apps/{MINE}/stop").json() == {"ok": True}
    with closing(open_db(caller.cfg)) as db:
        assert db.execute("SELECT status FROM apps WHERE app_id = ?", (MINE,)).fetchone()[0] == "stopped"
    assert caller.call("POST", f"/apps/{MINE}/reload", {}).status_code == 200
    # Deleting data has to be asked for.
    assert caller.call("POST", f"/apps/{MINE}/remove", {}).status_code == 400
    assert caller.call("POST", f"/apps/{MINE}/remove", {"keep_data": True}).status_code == 202
    assert (reloaded, removed) == ([MINE], [(MINE, True)])


def test_an_update_that_needs_review_is_left_to_the_owner(caller: Caller, monkeypatch: pytest.MonkeyPatch) -> None:
    caller.grant(manage_apps_grant("own"))
    asked: list[dict[str, Any]] = []

    async def reload(app_id: str, **kwargs: Any) -> Any:
        asked.append(kwargs)
        review = apps_routes.UpdateReviewRequiredResponse(False, True, [], [], "needs review")
        return apps_routes.Response(content=review)

    monkeypatch.setattr(platform, "reload_app_by_id", reload)
    response = caller.call("POST", f"/apps/{MINE}/reload", {"update": True})
    assert (response.status_code, response.json()["extra"]["code"]) == (409, "update_review_required")
    assert asked[0]["approve_new_permissions"] is False


# ─── Deploying ───


@pytest.fixture
def clone_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stands in for the network and podman: every clone is this directory, and nothing is built."""
    clone = tmp_path / "clone" / "repo"
    clone.mkdir(parents=True)
    (clone / "Dockerfile").write_text("FROM scratch\n")
    (clone / "cloudinabottle.toml").write_text(MANIFEST.format(extra=""))

    async def fake_clone(repo_url: str, return_to: str) -> Any:
        return parse_manifest_from_string((clone / "cloudinabottle.toml").read_text()), str(clone), None, None

    monkeypatch.setattr(apps_routes, "clone_with_github_fallback", fake_clone)
    monkeypatch.setattr("compute_space.core.apps.deploy_app_background", lambda *a, **k: None)
    return clone


def test_deploying_gives_only_grants_the_caller_holds(caller: Caller, clone_dir: Path) -> None:
    caller.grant(deploy_grant("https://github.com/acme"))
    caller.grant(manage_apps_grant("own"))
    caller.grant({"key": "HELD"}, SECRETS)

    body = {"repo_url": REPO, "grants": [{"service_url": SECRETS, "grant": {"key": "WANTED"}}]}
    refused = caller.call("POST", "/apps", body)
    assert (refused.status_code, refused.json()["extra"]["code"]) == (403, "grant_not_held")

    body = {"repo_url": REPO, "grants": [{"service_url": SECRETS, "grant": {"key": "HELD"}}]}
    response = caller.call("POST", "/apps", body)
    assert response.status_code == 200, response.text
    app_id = response.json()["app_id"]
    # Not the {"key": "WANTED"} its manifest asks for.
    assert [(p.service_url, p.grant) for p in get_all_permissions_v2(app_id)] == [(SECRETS, {"key": "HELD"})]
    assert caller.call("GET", f"/apps/{app_id}").json()["own"] is True


@pytest.mark.parametrize(
    "extra",
    [
        'capabilities = ["NET_ADMIN"]\n',
        "network_host = true\n",
        "[data]\naccess_all_app_data = true\n",
    ],
)
def test_only_the_owner_can_install_an_app_that_leaves_the_sandbox(
    caller: Caller, clone_dir: Path, extra: str
) -> None:
    caller.grant(deploy_grant(""))
    (clone_dir / "cloudinabottle.toml").write_text(MANIFEST.format(extra=extra))
    response = caller.call("POST", "/apps", {"repo_url": REPO})
    assert (response.status_code, response.json()["extra"]["code"]) == (403, "elevated_app")
    assert not clone_dir.exists()
    with closing(open_db(caller.cfg)) as db:
        assert db.execute("SELECT COUNT(*) FROM apps").fetchone()[0] == 2


@pytest.mark.parametrize("tier", ["app_data", "app_temp_data"])
def test_a_deployed_app_cannot_take_over_kept_data(caller: Caller, clone_dir: Path, tier: str) -> None:
    caller.grant(deploy_grant(""))
    root = caller.cfg.persistent_data_dir if tier == "app_data" else caller.cfg.temporary_data_dir
    os.makedirs(os.path.join(root, tier, "old-app"))
    assert caller.call("POST", "/apps", {"repo_url": REPO, "app_name": "old-app"}).status_code == 409
    with closing(open_db(caller.cfg)) as db:
        assert db.execute("SELECT COUNT(*) FROM apps").fetchone()[0] == 2


def test_a_taken_name_is_refused(caller: Caller, clone_dir: Path) -> None:
    caller.grant(deploy_grant(""))
    assert caller.call("POST", "/apps", {"repo_url": REPO, "app_name": "notes"}).status_code == 400


# ─── System ───


def test_system_info_and_logs(caller: Caller, monkeypatch: pytest.MonkeyPatch) -> None:
    caller.grant(READ_SYSTEM_GRANT)
    monkeypatch.setattr(platform, "read_log_tail", lambda: "a line")
    assert caller.call("GET", "/system/logs").text == "a line"
    assert set(caller.call("GET", "/system").json()) == {"version", "storage", "listening_ports"}
