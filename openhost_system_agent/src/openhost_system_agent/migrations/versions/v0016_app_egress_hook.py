"""Register the OCI hook that installs each app container's egress firewall.

compute_space annotates app containers so podman runs ``compute_space/core/egress/oci_hook.py`` on every container
start; the hook rejects private address ranges inside the container's network namespace.  Podman only runs hooks
from the directories listed in containers.conf, and refuses nothing when a hook is missing, so this lists the
directory, writes the hook config there, and installs the nft binary the hook calls.

Idempotent.  Kept byte-identical with the ansible tasks that provision fresh hosts (``ansible/tasks/containers.yml``);
a test enforces this.
"""

from __future__ import annotations

from openhost_system_agent.migrations.base import SystemMigration
from openhost_system_agent.migrations.helpers import run
from openhost_system_agent.migrations.helpers import run_apt_get
from openhost_system_agent.migrations.helpers import write_file

CONTAINERS_CONF_DIR = "/home/host/.config/containers"
CONTAINERS_CONF_PATH = f"{CONTAINERS_CONF_DIR}/containers.conf"
HOOKS_PARENT_DIR = f"{CONTAINERS_CONF_DIR}/oci"
HOOKS_DIR = f"{HOOKS_PARENT_DIR}/hooks.d"
EGRESS_HOOK_CONFIG_PATH = f"{HOOKS_DIR}/cib-egress.json"

CONTAINERS_CONF_CONTENT = """\
# Managed by Cloud in a Bottle; do not edit by hand.
[containers]
host_containers_internal_ip = "10.200.0.1"

[engine]
# Replaces podman's default list, so the pixi environment's own hook directory is kept alongside ours.
hooks_dir = [
  "/home/host/openhost/.pixi/envs/default/share/containers/oci/hooks.d",
  "/home/host/.config/containers/oci/hooks.d",
]
"""

EGRESS_HOOK_CONFIG_CONTENT = """\
{
  "version": "1.0.0",
  "hook": {
    "path": "/usr/bin/python3",
    "args": ["python3", "-I", "/home/host/openhost/compute_space/src/compute_space/core/egress/oci_hook.py"]
  },
  "when": {"annotations": {"^org\\\\.cloudinabottle\\\\.egress$": ".+"}},
  "stages": ["createRuntime"]
}
"""


class Migration0016AppEgressHook(SystemMigration):
    version = 16

    def up(self) -> None:
        run_apt_get("install", "-y", "nftables")
        write_file(CONTAINERS_CONF_PATH, CONTAINERS_CONF_CONTENT, mode=0o644)
        write_file(EGRESS_HOOK_CONFIG_PATH, EGRESS_HOOK_CONFIG_CONTENT, mode=0o644)
        for path in (CONTAINERS_CONF_DIR, CONTAINERS_CONF_PATH, HOOKS_PARENT_DIR, HOOKS_DIR, EGRESS_HOOK_CONFIG_PATH):
            run("chown", "host:host", path)
