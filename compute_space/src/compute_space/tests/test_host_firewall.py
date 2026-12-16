from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from compute_space.core import host_firewall
from compute_space.core.system_agent.client import SystemAgentError

_MANIFEST = '[app]\nname = "x"\nversion = "1"\n[runtime.container]\nimage = "Dockerfile"\nport = 8080\n'


@pytest.fixture
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE apps (app_id TEXT PRIMARY KEY, manifest_raw TEXT)")
    conn.execute("CREATE TABLE app_port_mappings (app_id TEXT, label TEXT, container_port INTEGER, host_port INTEGER)")
    conn.executemany(
        "INSERT INTO apps VALUES (?, ?)",
        [
            ("wg", _MANIFEST),
            ("other", None),
            ("vpn", _MANIFEST + "network_host = true\n"),
        ],
    )
    conn.executemany(
        "INSERT INTO app_port_mappings VALUES (?, ?, ?, ?)",
        [
            ("wg", "wireguard", 51823, 51823),
            ("other", "metrics", 9090, 9100),
            ("vpn", "wireguard", 51820, 9000),
            ("gone", "x", 1, 9999),
        ],
    )
    return conn


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> mock.Mock:
    ruleset = tmp_path / "firewall.nft"
    ruleset.write_text("")
    monkeypatch.setattr(host_firewall, "RULESET_PATH", str(ruleset))
    monkeypatch.setattr(host_firewall, "_synced", None)
    agent = mock.Mock()
    monkeypatch.setattr(host_firewall, "system_agent_set_firewall_ports_sync", agent)
    return agent


def _config(host: str = "127.0.0.1", port: int = 8080) -> Any:
    return mock.Mock(host=host, port=port)


def test_allows_the_ports_installed_apps_listen_on(db: sqlite3.Connection) -> None:
    assert host_firewall.allowed_ports(db, _config()) == [9100, 51820, 51823]


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5"])
def test_allows_the_router_port_when_it_listens_beyond_loopback(db: sqlite3.Connection, host: str) -> None:
    assert host_firewall.allowed_ports(db, _config(host)) == [8080, 9100, 51820, 51823]


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_leaves_a_loopback_router_port_closed(db: sqlite3.Connection, host: str) -> None:
    assert 8080 not in host_firewall.allowed_ports(db, _config(host))


def test_sync_is_a_no_op_without_the_firewall(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_firewall, "RULESET_PATH", "/nonexistent/firewall.nft")
    agent = mock.Mock()
    monkeypatch.setattr(host_firewall, "system_agent_set_firewall_ports_sync", agent)
    host_firewall.sync_host_firewall(db, _config())
    agent.assert_not_called()


def test_sync_only_calls_the_agent_when_the_ports_change(db: sqlite3.Connection, installed: mock.Mock) -> None:
    host_firewall.sync_host_firewall(db, _config())
    host_firewall.sync_host_firewall(db, _config())
    installed.assert_called_once_with([9100, 51820, 51823])
    db.execute("DELETE FROM apps WHERE app_id = 'other'")
    host_firewall.sync_host_firewall(db, _config())
    assert installed.call_args.args == ([51820, 51823],)


def test_a_failed_sync_is_retried_next_time(db: sqlite3.Connection, installed: mock.Mock) -> None:
    installed.side_effect = [SystemAgentError("boom"), None]
    host_firewall.sync_host_firewall(db, _config())
    host_firewall.sync_host_firewall(db, _config())
    assert installed.call_count == 2
