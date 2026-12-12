"""OCI ``createRuntime`` hook that installs an app container's egress firewall.

Podman runs this on every start of a container carrying ``EGRESS_ANNOTATION`` (including restarts it does on its
own under ``--restart``), after the container's network namespace exists and before the app's process runs.  It runs
inside the rootless user namespace as that namespace's root, which owns the container's network namespace, so it can
load nftables rules there without real root.  The app itself runs with ``--cap-drop=ALL`` and so can't remove them.

Executed by the system python3 (see the hook config written by ansible/tasks/containers.yml), so it uses only the
standard library and must not import compute_space.
"""

from __future__ import annotations

import enum
import json
import subprocess
import sys

EGRESS_ANNOTATION = "org.cloudinabottle.egress"
NFT_TABLE = "cib_egress"
NFT = "/usr/sbin/nft"
NSENTER = "/usr/bin/nsenter"

# The openhost0 dummy interface: the router (host.containers.internal) and the container-facing CoreDNS view.
ROUTER_GATEWAY_IP = "10.200.0.1"

# RFC 1918, link-local, and CGNAT (which Tailscale uses for tailnet addresses).
PRIVATE_IPV4_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")
# Unique local and link-local.
PRIVATE_IPV6_RANGES = ("fc00::/7", "fe80::/10")


class EgressPolicy(enum.StrEnum):
    # The internet and the router, but not the owner's network.
    LAN_BLOCKED = "lan-blocked"


def render_ruleset(policy: EgressPolicy) -> str:
    """The nftables script for ``policy``.  Idempotent: it replaces any existing table of the same name."""
    rules = [
        'oifname "lo" accept',
        f"ip daddr {ROUTER_GATEWAY_IP} accept",
        # IPv6 neighbor discovery runs over link-local addresses; without it the container has no IPv6 at all.
        "icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert, nd-router-solicit } accept",
    ]
    match policy:
        case EgressPolicy.LAN_BLOCKED:
            rules.append(f"ip daddr {{ {', '.join(PRIVATE_IPV4_RANGES)} }} reject")
            rules.append(f"ip6 daddr {{ {', '.join(PRIVATE_IPV6_RANGES)} }} reject")
    body = "".join(f"    {rule}\n" for rule in rules)
    return (
        f"table inet {NFT_TABLE} {{}}\n"
        f"delete table inet {NFT_TABLE}\n"
        f"table inet {NFT_TABLE} {{\n"
        "  chain output {\n"
        "    type filter hook output priority 0; policy accept;\n"
        f"{body}"
        "  }\n"
        "}\n"
    )


def main() -> None:
    # A missing annotation or an unknown policy raises, and a failing hook makes the runtime refuse to start the
    # container: an app never runs without the firewall it was meant to have.
    state = json.load(sys.stdin)
    policy = EgressPolicy(state["annotations"][EGRESS_ANNOTATION])
    subprocess.run(
        [NSENTER, f"--net=/proc/{state['pid']}/ns/net", NFT, "-f", "-"],
        input=render_ruleset(policy),
        text=True,
        check=True,
    )


if __name__ == "__main__":
    main()
