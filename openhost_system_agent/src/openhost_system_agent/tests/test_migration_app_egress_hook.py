from __future__ import annotations

import json
from pathlib import Path

import pytest

from openhost_system_agent.migrations.versions import v0016_app_egress_hook as migration
from openhost_system_agent.migrations.versions.v0016_app_egress_hook import CONTAINERS_CONF_CONTENT
from openhost_system_agent.migrations.versions.v0016_app_egress_hook import CONTAINERS_CONF_PATH
from openhost_system_agent.migrations.versions.v0016_app_egress_hook import EGRESS_HOOK_CONFIG_CONTENT
from openhost_system_agent.migrations.versions.v0016_app_egress_hook import EGRESS_HOOK_CONFIG_PATH
from openhost_system_agent.migrations.versions.v0016_app_egress_hook import HOOKS_DIR
from openhost_system_agent.migrations.versions.v0016_app_egress_hook import Migration0016AppEgressHook

_REPO_ROOT = Path(__file__).resolve().parents[4]


def test_installs_nft_and_writes_host_owned_config(monkeypatch: pytest.MonkeyPatch) -> None:
    written: dict[str, tuple[str, int]] = {}
    apt: list[tuple[str, ...]] = []
    runs: list[tuple[str, ...]] = []

    def fake_write_file(path: str, content: str, *, mode: int = 0o600) -> None:
        written[path] = (content, mode)

    monkeypatch.setattr(migration, "write_file", fake_write_file)
    monkeypatch.setattr(migration, "run_apt_get", lambda *args: apt.append(args))
    monkeypatch.setattr(migration, "run", lambda *cmd: runs.append(cmd))

    Migration0016AppEgressHook().up()

    assert apt == [("install", "-y", "nftables")]
    assert written == {
        CONTAINERS_CONF_PATH: (CONTAINERS_CONF_CONTENT, 0o644),
        EGRESS_HOOK_CONFIG_PATH: (EGRESS_HOOK_CONFIG_CONTENT, 0o644),
    }
    # The agent runs as root; rootless podman reads these as the host user.
    chowned = {cmd[2] for cmd in runs if cmd[:2] == ("chown", "host:host")}
    assert {CONTAINERS_CONF_PATH, HOOKS_DIR, EGRESS_HOOK_CONFIG_PATH} <= chowned


def test_containers_conf_lists_the_hook_dir() -> None:
    assert f'"{HOOKS_DIR}",' in CONTAINERS_CONF_CONTENT
    assert EGRESS_HOOK_CONFIG_PATH.startswith(HOOKS_DIR + "/")


def test_hook_config_targets_the_annotated_containers() -> None:
    config = json.loads(EGRESS_HOOK_CONFIG_CONTENT)
    script = config["hook"]["args"][-1]
    assert script.startswith("/home/host/openhost/")
    assert (_REPO_ROOT / script.removeprefix("/home/host/openhost/")).is_file()
    # Same annotation compute_space stamps on app containers (compute_space/core/egress/oci_hook.py).
    assert config["when"]["annotations"] == {r"^org\.cloudinabottle\.egress$": ".+"}
    assert config["stages"] == ["createRuntime"]


def _ansible_copy_content(task_name: str) -> str:
    """The ``copy: content: |`` literal block of the named task in ansible/tasks/containers.yml."""
    text = (_REPO_ROOT / "ansible" / "tasks" / "containers.yml").read_text()
    task = text[text.index(f"- name: {task_name}\n") :]
    marker = "content: |\n"
    start = task.index(marker) + len(marker)
    indent = " " * 6
    lines: list[str] = []
    for line in task[start:].splitlines():
        if line.startswith(indent):
            lines.append(line[len(indent) :])
        elif line.strip() == "":
            lines.append("")
        else:
            break
    return "\n".join(lines).rstrip("\n") + "\n"


def test_containers_conf_matches_ansible_byte_for_byte() -> None:
    assert _ansible_copy_content("Configure host user podman containers.conf") == CONTAINERS_CONF_CONTENT


def test_hook_config_matches_ansible_byte_for_byte() -> None:
    assert _ansible_copy_content("Configure the app egress OCI hook") == EGRESS_HOOK_CONFIG_CONTENT
