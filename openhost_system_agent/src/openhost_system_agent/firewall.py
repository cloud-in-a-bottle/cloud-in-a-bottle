"""Manage the host firewall that keeps app listeners off the network.

Apps normally publish only to 127.0.0.1, so everything reaches them through the router and its auth. A
``network_host`` app (eg Home Assistant, which needs LAN device discovery) shares the host's network instead, and
anything it listens on all interfaces would be reachable from outside the machine without that auth. This firewall
closes that: inbound traffic is dropped unless it is for the instance's own services, a port an app declared in
``[[ports]]``, or UDP from the local network (multicast, broadcast, and private source addresses), which LAN
discovery protocols like mDNS and SSDP need. Forwarded traffic and outbound connections are not filtered.

The ruleset lives in its own nftables table, loaded at boot by a oneshot unit. The ports apps declare change at
runtime, so they are kept in a named set the router updates through ``openhost_system_agent firewall set-ports``.
Root-only.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from openhost_system_agent.migrations.helpers import run_apt_get
from openhost_system_agent.migrations.helpers import write_file
from openhost_system_agent.protocol import FirewallPorts

TABLE = "openhost_firewall"
PORTS_SET = "allowed_ports"

RULESET_PATH = "/etc/openhost/firewall.nft"
PORTS_PATH = "/etc/openhost/firewall-ports.nft"
UNIT_NAME = "openhost-firewall.service"
UNIT_PATH = f"/etc/systemd/system/{UNIT_NAME}"

# Ports the instance itself serves: SSH, DNS (CoreDNS is the zone's authoritative server), HTTP and HTTPS (Caddy).
CORE_TCP_PORTS = (22, 53, 80, 443)
CORE_UDP_PORTS = (53,)

# Source ranges treated as the local network for UDP. A cloud host's private network counts too.
LAN_IPV4 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
LAN_IPV6 = ("fe80::/10", "fc00::/7")


def _set(values: tuple[int, ...] | tuple[str, ...]) -> str:
    return "{ " + ", ".join(str(v) for v in values) + " }"


# The leading `table` + `delete table` make reloading atomic and idempotent: the first creates the table when it's
# missing so the delete always succeeds, all in one transaction with the new definition.
RULESET = f"""#!/usr/sbin/nft -f
# Managed by Cloud in a Bottle; do not edit by hand.
table inet {TABLE}
delete table inet {TABLE}

table inet {TABLE} {{
	set {PORTS_SET} {{
		type inet_service
	}}

	chain input {{
		type filter hook input priority filter; policy drop;

		iif "lo" accept
		ct state established,related accept
		ct state invalid drop
		meta l4proto {{ icmp, ipv6-icmp, igmp }} accept

		tcp dport {_set(CORE_TCP_PORTS)} accept
		udp dport {_set(CORE_UDP_PORTS)} accept
		tcp dport @{PORTS_SET} accept
		udp dport @{PORTS_SET} accept

		udp sport 67 udp dport 68 accept
		ip6 saddr fe80::/10 udp sport 547 udp dport 546 accept

		meta pkttype {{ broadcast, multicast }} meta l4proto udp accept
		ip saddr {_set(LAN_IPV4)} meta l4proto udp accept
		ip6 saddr {_set(LAN_IPV6)} meta l4proto udp accept
	}}
}}
"""


def ports_file_content(ports: list[int]) -> str:
    lines = ["# Managed by Cloud in a Bottle; do not edit by hand.", f"flush set inet {TABLE} {PORTS_SET}"]
    if ports:
        lines.append(f"add element inet {TABLE} {PORTS_SET} {_set(tuple(ports))}")
    return "\n".join(lines) + "\n"


def unit_content(nft: str) -> str:
    return (
        "# Managed by Cloud in a Bottle; do not edit by hand.\n"
        "[Unit]\n"
        "Description=Cloud in a Bottle host firewall\n"
        "DefaultDependencies=no\n"
        "After=local-fs.target nftables.service\n"
        "Wants=network-pre.target\n"
        "Before=network-pre.target shutdown.target\n"
        "Conflicts=shutdown.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"ExecStart={nft} -f {RULESET_PATH}\n"
        f"ExecStart={nft} -f {PORTS_PATH}\n"
        "\n"
        "[Install]\n"
        "WantedBy=sysinit.target\n"
    )


def _require_root() -> None:
    if os.geteuid() != 0:
        raise RuntimeError("firewall operations must be run as root")


def _running_in_container() -> bool:
    # A container has no host network stack of its own to firewall.
    return Path("/run/.containerenv").exists() or Path("/.dockerenv").exists()


def _nft() -> str:
    nft = shutil.which("nft") or ("/usr/sbin/nft" if Path("/usr/sbin/nft").exists() else None)
    if nft is None:
        raise RuntimeError("nft not found")
    return nft


def _load(path: str) -> None:
    result = subprocess.run([_nft(), "-f", path], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"nft -f {path} failed (exit {result.returncode}): {result.stderr.strip()}")


def validate_ports(ports: list[int]) -> list[int]:
    for port in ports:
        if not 1 <= port <= 65535:
            raise ValueError(f"invalid port: {port}")
    return sorted(set(ports))


def install_firewall() -> None:
    """Install and load the firewall. Idempotent; keeps the ports already allowed."""
    _require_root()
    if _running_in_container():
        return
    if shutil.which("nft") is None and not Path("/usr/sbin/nft").exists():
        run_apt_get("update", "-qq")
        run_apt_get("install", "-y", "-qq", "nftables")
    nft = _nft()
    write_file(RULESET_PATH, RULESET, mode=0o644)
    if not Path(PORTS_PATH).exists():
        write_file(PORTS_PATH, ports_file_content([]), mode=0o644)
    write_file(UNIT_PATH, unit_content(nft), mode=0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", UNIT_NAME], check=True, capture_output=True)
    result = subprocess.run(["systemctl", "restart", UNIT_NAME], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"starting {UNIT_NAME} failed: {result.stderr.strip()} (see journalctl -u {UNIT_NAME})")


def set_allowed_ports(ports: list[int]) -> FirewallPorts:
    """Replace the set of app ports let through the firewall, now and at boot."""
    _require_root()
    allowed = validate_ports(ports)
    if not Path(RULESET_PATH).exists():
        raise RuntimeError("the host firewall is not installed")
    write_file(PORTS_PATH, ports_file_content(allowed), mode=0o644)
    _load(PORTS_PATH)
    return FirewallPorts(ports=allowed)
