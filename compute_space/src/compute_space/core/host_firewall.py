"""Keep the host firewall's allowed ports (see openhost_system_agent.firewall) in line with what apps publish.

Allowed: every ``[[ports]]`` port (the host port, or for a ``network_host`` app, which isn't published but binds the
port itself, the container port), plus the router's own port when it listens beyond loopback (the VM appliance serves
the dashboard on :8080). A no-op where the firewall isn't installed, eg dev machines and CI.
"""

from __future__ import annotations

import ipaddress
import os
import sqlite3
import threading

from compute_space.config import Config
from compute_space.core.logging import logger
from compute_space.core.manifest import parse_manifest_from_string
from compute_space.core.system_agent.client import SystemAgentError
from compute_space.core.system_agent.client import system_agent_set_firewall_ports_sync
from openhost_system_agent.firewall import RULESET_PATH

_lock = threading.Lock()
_synced: list[int] | None = None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _network_host(manifest_raw: str | None) -> bool:
    try:
        return parse_manifest_from_string(manifest_raw or "").network_host
    except ValueError:
        return False


def allowed_ports(db: sqlite3.Connection, config: Config) -> list[int]:
    rows = db.execute(
        "SELECT a.manifest_raw, m.host_port, m.container_port FROM app_port_mappings m JOIN apps a ON a.app_id = m.app_id"
    ).fetchall()
    ports = {container_port if _network_host(raw) else host_port for raw, host_port, container_port in rows}
    ports.discard(0)
    if not _is_loopback(config.host):
        ports.add(config.port)
    return sorted(ports)


def sync_host_firewall(db: sqlite3.Connection, config: Config) -> None:
    """Best-effort: a failure is logged and retried on the next sync, and never takes an app down. Until then a new
    port stays closed, and a removed app's port stays open."""
    global _synced
    if not os.path.exists(RULESET_PATH):
        return
    with _lock:
        ports = allowed_ports(db, config)
        if ports == _synced:
            return
        try:
            system_agent_set_firewall_ports_sync(ports)
        except SystemAgentError:
            logger.exception("Failed to update the host firewall's allowed ports to {}", ports)
            return
        _synced = ports
