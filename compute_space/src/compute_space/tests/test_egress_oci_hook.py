from __future__ import annotations

import io
import json
import subprocess
from typing import Any

import pytest

from compute_space.core.containers import CONTAINER_GATEWAY_IP
from compute_space.core.egress import oci_hook
from compute_space.core.egress.oci_hook import EGRESS_ANNOTATION
from compute_space.core.egress.oci_hook import NFT_TABLE
from compute_space.core.egress.oci_hook import PRIVATE_IPV4_RANGES
from compute_space.core.egress.oci_hook import PRIVATE_IPV6_RANGES
from compute_space.core.egress.oci_hook import ROUTER_GATEWAY_IP
from compute_space.core.egress.oci_hook import EgressPolicy
from compute_space.core.egress.oci_hook import render_ruleset


def test_gateway_matches_container_gateway() -> None:
    # The hook can't import compute_space, so it keeps its own copy of the gateway address.
    assert ROUTER_GATEWAY_IP == CONTAINER_GATEWAY_IP


def test_lan_blocked_rejects_private_ranges_after_allowing_loopback_and_gateway() -> None:
    ruleset = render_ruleset(EgressPolicy.LAN_BLOCKED)
    accept_gateway = ruleset.index(f"ip daddr {ROUTER_GATEWAY_IP} accept")
    reject_v4 = ruleset.index("ip daddr { " + ", ".join(PRIVATE_IPV4_RANGES) + " } reject")
    reject_v6 = ruleset.index("ip6 daddr { " + ", ".join(PRIVATE_IPV6_RANGES) + " } reject")
    # The gateway sits inside 10/8, so its accept must come first.
    assert ruleset.index('oifname "lo" accept') < accept_gateway < reject_v4 < reject_v6
    assert "nd-neighbor-solicit" in ruleset


def test_ruleset_replaces_an_existing_table() -> None:
    ruleset = render_ruleset(EgressPolicy.LAN_BLOCKED)
    # Declaring then deleting the table first makes reloading the hook idempotent.
    assert ruleset.startswith(f"table inet {NFT_TABLE} {{}}\ndelete table inet {NFT_TABLE}\n")


def _run_main(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, **kwargs})
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(oci_hook.sys, "stdin", io.StringIO(json.dumps(state)))
    monkeypatch.setattr(oci_hook.subprocess, "run", fake_run)
    oci_hook.main()
    return calls


def test_main_loads_the_policy_into_the_container_netns(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run_main(monkeypatch, {"pid": 4242, "annotations": {EGRESS_ANNOTATION: "lan-blocked"}})
    assert len(calls) == 1
    assert calls[0]["cmd"] == [oci_hook.NSENTER, "--net=/proc/4242/ns/net", oci_hook.NFT, "-f", "-"]
    assert calls[0]["input"] == render_ruleset(EgressPolicy.LAN_BLOCKED)
    assert calls[0]["check"] is True


def test_main_rejects_an_unknown_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError):
        _run_main(monkeypatch, {"pid": 1, "annotations": {EGRESS_ANNOTATION: "wide-open"}})


def test_main_fails_without_the_annotation(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(KeyError):
        _run_main(monkeypatch, {"pid": 1, "annotations": {}})
