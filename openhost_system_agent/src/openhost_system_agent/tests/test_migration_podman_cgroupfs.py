from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from openhost_system_agent.migrations.versions import v0016_podman_cgroupfs
from openhost_system_agent.migrations.versions.v0016_podman_cgroupfs import CONTAINERS_CONF
from openhost_system_agent.migrations.versions.v0016_podman_cgroupfs import Migration0016PodmanCgroupfs

_REPO_ROOT = Path(__file__).resolve().parents[4]


def test_writes_host_user_containers_conf(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    written: list[tuple[str, str, int]] = []
    monkeypatch.setattr(v0016_podman_cgroupfs, "run", lambda *cmd: calls.append(cmd))
    monkeypatch.setattr(
        v0016_podman_cgroupfs,
        "write_file",
        lambda path, content, *, mode: written.append((path, content, mode)),
    )

    Migration0016PodmanCgroupfs().up()

    path = "/home/host/.config/containers/containers.conf"
    assert calls == [
        ("install", "-d", "-o", "host", "-g", "host", "-m", "0755", "/home/host/.config/containers"),
        ("chown", "host:host", path),
    ]
    assert written == [(path, CONTAINERS_CONF, 0o644)]


def test_pins_cgroupfs_and_keeps_gateway_ip() -> None:
    conf = tomllib.loads(CONTAINERS_CONF)
    assert conf == {
        "containers": {"host_containers_internal_ip": "10.200.0.1"},
        "engine": {"cgroup_manager": "cgroupfs"},
    }


def test_matches_ansible_containers_conf() -> None:
    tasks = (_REPO_ROOT / "ansible/tasks/containers.yml").read_text()
    indented = "".join(f"      {line}\n" if line else "\n" for line in CONTAINERS_CONF.splitlines())
    assert indented in tasks
