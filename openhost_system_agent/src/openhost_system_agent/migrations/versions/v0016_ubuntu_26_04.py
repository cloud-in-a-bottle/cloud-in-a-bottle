from __future__ import annotations

from openhost_system_agent.migrations.base import SystemMigration
from openhost_system_agent.os_upgrade import require_ubuntu_upgraded


class Migration0016Ubuntu2604(SystemMigration):
    """Holds back every later migration until the host runs Ubuntu 26.04. The upgrade itself needs reboots and more
    time than an update walk allows, so it runs separately (see os_upgrade.py)."""

    version = 16

    def up(self) -> None:
        require_ubuntu_upgraded()
