from __future__ import annotations

from openhost_system_agent.migrations.base import SystemMigration
from openhost_system_agent.migrations.helpers import run
from openhost_system_agent.migrations.helpers import write_file

CONTAINERS_CONF_DIR = "/home/host/.config/containers"
CONTAINERS_CONF_PATH = f"{CONTAINERS_CONF_DIR}/containers.conf"

# Same content as ansible/tasks/containers.yml writes. Podman builds that link libsystemd (conda-forge's, from 5.8.3
# build 2 on) default rootless podman to the systemd cgroup manager, which conda-forge's crun doesn't support. Pinning
# cgroupfs keeps what hosts used before: app containers' cgroups under libpod_parent, with their limits enforced.
CONTAINERS_CONF = (
    "# Managed by Cloud in a Bottle; do not edit by hand.\n"
    "[containers]\n"
    'host_containers_internal_ip = "10.200.0.1"\n'
    "\n"
    "[engine]\n"
    'cgroup_manager = "cgroupfs"\n'
)


class Migration0016PodmanCgroupfs(SystemMigration):
    """Pin rootless podman's cgroup manager to cgroupfs before a podman that defaults to systemd is installed.

    Migrations run before the release's ``pixi install``, so the setting is in place when the new podman first runs.
    """

    version = 16

    def up(self) -> None:
        run("install", "-d", "-o", "host", "-g", "host", "-m", "0755", CONTAINERS_CONF_DIR)
        write_file(CONTAINERS_CONF_PATH, CONTAINERS_CONF, mode=0o644)
        run("chown", "host:host", CONTAINERS_CONF_PATH)
