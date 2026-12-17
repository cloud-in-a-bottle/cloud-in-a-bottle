"""Install the host firewall (see openhost_system_agent.firewall).

Runs on fresh hosts too, since ansible applies pending migrations after provisioning. The ports apps declare are
filled in by the router when it starts, so they are briefly blocked between this migration and that.
"""

from __future__ import annotations

from openhost_system_agent.firewall import install_firewall
from openhost_system_agent.migrations.base import SystemMigration


class Migration0016HostFirewall(SystemMigration):
    version = 16

    def up(self) -> None:
        install_firewall()
