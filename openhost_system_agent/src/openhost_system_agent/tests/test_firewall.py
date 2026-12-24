from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import cappa
import pytest

import openhost_system_agent.cli as cli
import openhost_system_agent.firewall as firewall
from openhost_system_agent.protocol import FirewallPorts


@pytest.fixture
def fake_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(firewall, "RULESET_PATH", str(tmp_path / "firewall.nft"))
    monkeypatch.setattr(firewall, "PORTS_PATH", str(tmp_path / "firewall-ports.nft"))
    monkeypatch.setattr(firewall, "UNIT_PATH", str(tmp_path / "openhost-firewall.service"))
    monkeypatch.setattr(firewall.os, "geteuid", lambda: 0)
    monkeypatch.setattr(firewall.subprocess, "run", fake_run)
    monkeypatch.setattr(firewall, "_running_in_container", lambda: False)
    monkeypatch.setattr(firewall.shutil, "which", lambda name: f"/usr/sbin/{name}")
    return calls


def test_ruleset_drops_by_default_and_keeps_core_services_open() -> None:
    assert "type filter hook input priority filter; policy drop;" in firewall.RULESET
    assert "tcp dport { 22, 53, 80, 443 } accept" in firewall.RULESET
    assert "udp dport { 53 } accept" in firewall.RULESET
    assert "ct state established,related accept" in firewall.RULESET
    assert "chain forward" not in firewall.RULESET


def test_ruleset_lets_lan_discovery_through_but_not_tcp_from_the_lan() -> None:
    assert "meta pkttype { broadcast, multicast } meta l4proto udp accept" in firewall.RULESET
    lan_rules = [line for line in firewall.RULESET.splitlines() if "saddr {" in line]
    assert lan_rules and all(line.strip().endswith("meta l4proto udp accept") for line in lan_rules)


def test_ports_file_flushes_then_adds() -> None:
    assert firewall.ports_file_content([51823, 8080]) == (
        "# Managed by Cloud in a Bottle; do not edit by hand.\n"
        "flush set inet openhost_firewall allowed_ports\n"
        "add element inet openhost_firewall allowed_ports { 51823, 8080 }\n"
    )
    assert "add element" not in firewall.ports_file_content([])


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_rejects_invalid_ports(port: int) -> None:
    with pytest.raises(ValueError, match="invalid port"):
        firewall.validate_ports([port])


def test_requires_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(firewall.os, "geteuid", lambda: 1000)
    with pytest.raises(RuntimeError, match="must be run as root"):
        firewall.set_allowed_ports([8080])


def test_install_writes_and_loads_the_ruleset(fake_host: list[list[str]]) -> None:
    firewall.install_firewall()
    assert Path(firewall.RULESET_PATH).read_text() == firewall.RULESET
    assert Path(firewall.PORTS_PATH).read_text() == firewall.ports_file_content([])
    unit = Path(firewall.UNIT_PATH).read_text()
    assert f"ExecStart=/usr/sbin/nft -f {firewall.RULESET_PATH}\n" in unit
    assert f"ExecStart=/usr/sbin/nft -f {firewall.PORTS_PATH}\n" in unit
    assert ["systemctl", "enable", firewall.UNIT_NAME] in fake_host
    assert fake_host[-1] == ["systemctl", "restart", firewall.UNIT_NAME]


def test_reinstall_keeps_the_allowed_ports(fake_host: list[list[str]]) -> None:
    Path(firewall.RULESET_PATH).write_text("old")
    Path(firewall.PORTS_PATH).write_text(firewall.ports_file_content([51823]))
    firewall.install_firewall()
    assert Path(firewall.PORTS_PATH).read_text() == firewall.ports_file_content([51823])


def test_install_skips_containers(fake_host: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(firewall, "_running_in_container", lambda: True)
    firewall.install_firewall()
    assert fake_host == []
    assert not Path(firewall.RULESET_PATH).exists()


def test_set_ports_persists_and_loads(fake_host: list[list[str]]) -> None:
    Path(firewall.RULESET_PATH).write_text(firewall.RULESET)
    assert firewall.set_allowed_ports([51823, 8080, 8080]).ports == [8080, 51823]
    assert Path(firewall.PORTS_PATH).read_text() == firewall.ports_file_content([8080, 51823])
    assert fake_host == [["/usr/sbin/nft", "-f", firewall.PORTS_PATH]]


def test_set_ports_needs_the_firewall_installed(fake_host: list[list[str]]) -> None:
    with pytest.raises(RuntimeError, match="not installed"):
        firewall.set_allowed_ports([8080])
    assert fake_host == []


def test_a_failed_load_is_reported(fake_host: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    Path(firewall.RULESET_PATH).write_text(firewall.RULESET)
    monkeypatch.setattr(
        firewall.subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, "", "syntax error")
    )
    with pytest.raises(RuntimeError, match="syntax error"):
        firewall.set_allowed_ports([8080])


@pytest.mark.parametrize(("argv", "ports"), [([], []), (["8080", "51823"], [8080, 51823])])
def test_cli_set_ports(monkeypatch: pytest.MonkeyPatch, argv: list[str], ports: list[int]) -> None:
    calls: list[list[int]] = []
    monkeypatch.setattr(cli, "set_allowed_ports", lambda p: calls.append(p) or FirewallPorts(ports=p))
    cappa.invoke(cli.SystemAgent, argv=["firewall", "set-ports", *argv])
    assert calls == [ports]
