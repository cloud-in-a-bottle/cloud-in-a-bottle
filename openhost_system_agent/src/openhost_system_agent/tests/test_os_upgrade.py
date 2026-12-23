import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

import openhost_system_agent.apply_after_checkout as aac
from openhost_system_agent import cli
from openhost_system_agent import os_upgrade
from openhost_system_agent import update
from openhost_system_agent.detach import ApplyAlreadyRunningError
from openhost_system_agent.migrations import runner
from openhost_system_agent.migrations.migration_log import read_log
from openhost_system_agent.migrations.versions.v0016_ubuntu_26_04 import Migration0016Ubuntu2604
from openhost_system_agent.updater import progress


class _Host:
    """A fake host: records commands, and changes version when the release upgrader runs."""

    def __init__(self, version: str, reboot_flag: Path) -> None:
        self.version = version
        self.reboot_flag = reboot_flag
        self.upgrade_works = True
        self.updates_need_reboot = False
        self.commands: list[str] = []


@pytest.fixture
def make_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], _Host]:
    def make(version: str) -> _Host:
        flag = tmp_path / "reboot-required"
        host = _Host(version, flag)

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            host.commands.append(" ".join(cmd))
            if cmd[0] == "do-release-upgrade" and host.upgrade_works:
                host.version = os_upgrade.REQUIRED_UBUNTU
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_apt(*args: str, check: bool = True) -> None:
            host.commands.append("apt-get " + " ".join(args))
            if "full-upgrade" in args and host.updates_need_reboot:
                flag.touch()

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(os_upgrade, "run_apt_get", fake_apt)
        monkeypatch.setattr(os_upgrade, "ubuntu_version", lambda: host.version)
        monkeypatch.setattr(os_upgrade, "packages_broken", lambda: False)
        monkeypatch.setattr(os_upgrade, "reboot_if_safe", flag.exists)
        monkeypatch.setattr(os_upgrade, "REBOOT_REQUIRED_PATH", flag)
        for name in ("_UNIT_PATH", "_ERROR_PATH", "_LOG_PATH", "_RELEASE_UPGRADES_PATH"):
            monkeypatch.setattr(os_upgrade, name, tmp_path / name)
        monkeypatch.setenv("NEEDRESTART_SUSPEND", "")
        monkeypatch.setenv("DEBIAN_FRONTEND", "")
        return host

    return make


def _ran_release_upgrade(host: _Host) -> bool:
    return any(c.startswith("do-release-upgrade") for c in host.commands)


def test_pending_updates_reboot_before_the_release_upgrade(make_host: Callable[[str], _Host]) -> None:
    host = make_host("24.04")
    host.updates_need_reboot = True
    assert os_upgrade.advance_os_upgrade() is False
    assert not _ran_release_upgrade(host)


def test_release_upgrade_ends_in_a_reboot(make_host: Callable[[str], _Host]) -> None:
    host = make_host("24.04")
    assert os_upgrade.advance_os_upgrade() is False
    assert _ran_release_upgrade(host)
    assert host.version == "26.04"
    assert host.reboot_flag.exists()


def test_finished_once_booted_into_the_new_release(make_host: Callable[[str], _Host]) -> None:
    host = make_host("26.04")
    assert os_upgrade.advance_os_upgrade() is True
    assert not _ran_release_upgrade(host)
    assert host.commands[-1].startswith("systemctl start apt-daily.timer")


def test_upgrader_that_changes_nothing_is_a_failure(make_host: Callable[[str], _Host]) -> None:
    host = make_host("24.04")
    host.upgrade_works = False
    with pytest.raises(RuntimeError, match="did not go through"):
        os_upgrade.advance_os_upgrade()
    assert host.commands[-1].startswith("systemctl start apt-daily.timer")


def test_version_is_read_afresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os_release = tmp_path / "os-release"
    monkeypatch.setattr(os_upgrade, "_OS_RELEASE_PATH", os_release)
    for version in ("24.04", "26.04"):
        os_release.write_text(f'NAME="Ubuntu"\nVERSION_ID="{version}"\nID=ubuntu\n')
        assert os_upgrade.ubuntu_version() == version


def test_failure_is_kept_until_the_next_attempt(make_host: Callable[[str], _Host]) -> None:
    host = make_host("24.04")
    os_upgrade.finish_os_upgrade(error="no space")
    assert os_upgrade.os_upgrade_error() == "no space"
    assert host.commands[-1] == f"systemctl disable {os_upgrade.OS_UPGRADE_UNIT}"
    os_upgrade.start_os_upgrade()
    assert os_upgrade.os_upgrade_error() is None


@pytest.mark.parametrize(("version", "broken"), [("24.04", False), ("26.04", True)])
def test_migration_pauses_without_recording_a_failure(
    version: str, broken: bool, make_host: Callable[[str], _Host], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_host(version)
    monkeypatch.setattr(os_upgrade, "packages_broken", lambda: broken)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(runner, "require_router_stopped", Mock())
    monkeypatch.setattr(runner, "validate_registry", Mock())
    log = tmp_path / "migrations.jsonl"
    log.write_text(json.dumps({"version": 15, "success": True}) + "\n")
    with pytest.raises(os_upgrade.UbuntuUpgradeRequiredError):
        runner.apply_system_migrations(str(log), [Migration0016Ubuntu2604()])
    assert [entry.version for entry in read_log(str(log))] == [15]


def test_walk_serves_from_the_current_ref_while_ubuntu_upgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def step(name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: calls.append(name)

    def pause() -> None:
        raise os_upgrade.UbuntuUpgradeRequiredError("24.04")

    def install(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append("install")
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(aac, "reclaim_host_ownership", Mock())
    monkeypatch.setattr(aac, "apply_system_migrations", pause)
    monkeypatch.setattr(subprocess, "run", install)
    monkeypatch.setattr(aac, "_next_step", step("next step"))
    monkeypatch.setattr(progress, "record", Mock())
    monkeypatch.setattr(aac, "start_openhost", step("start openhost"))
    monkeypatch.setattr(aac, "start_os_upgrade", step("upgrade ubuntu"))
    aac._apply(str(tmp_path))
    assert calls == ["install", "start openhost", "upgrade ubuntu"]


def test_updates_wait_for_the_upgrade_except_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    detach = Mock()
    monkeypatch.setattr(update, "is_detached", lambda: False)
    monkeypatch.setattr(update, "apply_is_running", lambda: False)
    monkeypatch.setattr(update, "os_upgrade_is_running", lambda: True)
    monkeypatch.setattr(progress, "reset_progress", Mock())
    monkeypatch.setattr(update, "detach_apply", detach)
    with pytest.raises(ApplyAlreadyRunningError):
        update.start_apply()
    detach.assert_not_called()
    update.start_apply(finishing_os_upgrade=True)
    detach.assert_called_once()


@pytest.mark.parametrize("finished", [True, False])
def test_run_resumes_the_walk_only_once_finished(finished: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    finish, resume = Mock(), Mock()
    monkeypatch.setattr(cli, "advance_os_upgrade", lambda: finished)
    monkeypatch.setattr(cli, "finish_os_upgrade", finish)
    monkeypatch.setattr(cli, "start_apply", resume)
    monkeypatch.setattr(cli, "wait_for_podman", Mock())
    cli.OsUpgradeCmd().run()
    assert finish.called is finished
    assert resume.called is finished


def test_run_stops_resuming_after_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    finish = Mock()
    monkeypatch.setattr(cli, "advance_os_upgrade", Mock(side_effect=RuntimeError("no space")))
    monkeypatch.setattr(cli, "finish_os_upgrade", finish)
    with pytest.raises(SystemExit):
        cli.OsUpgradeCmd().run()
    finish.assert_called_once_with(error="no space")
