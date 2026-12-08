from __future__ import annotations

import datetime
import fcntl
import os
import subprocess
from pathlib import Path

import pytest

from openhost_system_agent import reboot
from openhost_system_agent.updater import paths as updater_paths


class _Host:
    """Stands in for systemctl and dpkg, recording what was run."""

    def __init__(self) -> None:
        self.apt_state = "inactive"
        self.audit = ""
        self.reboot_returncode = 0
        self.calls: list[list[str]] = []

    def run(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[:2] == ["systemctl", "show"]:
            # One state per unit asked about; the upgrade unit is the one that installs.
            states = ["inactive"] * (len(cmd) - 5) + [self.apt_state]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(states) + "\n", stderr="")
        if cmd == ["dpkg", "--audit"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=self.audit, stderr="")
        if cmd == ["systemctl", "reboot"]:
            return subprocess.CompletedProcess(cmd, self.reboot_returncode, stdout="", stderr="refused")
        raise AssertionError(f"unexpected command {cmd}")

    @property
    def rebooted(self) -> bool:
        return ["systemctl", "reboot"] in self.calls


class _ShutDown(Exception):
    """The shutdown stopping the walk while it waits."""


def _shut_down(_seconds: float) -> None:
    raise _ShutDown


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    monkeypatch.setenv(updater_paths.DATA_DIR_ENV, str(tmp_path / "data"))
    monkeypatch.setattr(reboot, "REBOOT_REQUIRED_PATH", tmp_path / "reboot-required")
    monkeypatch.setattr(reboot, "REBOOT_REQUIRED_PKGS_PATH", tmp_path / "reboot-required.pkgs")
    fake = _Host()
    monkeypatch.setattr("openhost_system_agent.reboot.subprocess.run", fake.run)
    monkeypatch.setattr("openhost_system_agent.reboot.time.sleep", _shut_down)
    lock = tmp_path / "lock-frontend"
    lock.write_text("")
    monkeypatch.setattr(reboot, "_DPKG_LOCKS", (lock, tmp_path / "missing-lock"))
    return fake


def _record_reboot_at(at: datetime.datetime) -> None:
    path = reboot._last_reboot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(at.isoformat())


def _require_reboot(*packages: str) -> None:
    reboot.REBOOT_REQUIRED_PATH.write_text("*** System restart required ***\n")
    if packages:
        reboot.REBOOT_REQUIRED_PKGS_PATH.write_text("".join(f"{p}\n" for p in packages))


def test_no_flag_means_no_reboot(host: _Host) -> None:
    status = reboot.get_reboot_status()
    assert not status.required and not status.pending
    # Nothing on the host is consulted when no package asked for a reboot.
    assert host.calls == []


def test_flag_makes_a_reboot_pending(host: _Host) -> None:
    _require_reboot("linux-image-6.8.0-90-generic", "linux-base", "linux-image-6.8.0-90-generic")
    status = reboot.get_reboot_status()
    assert status.pending
    assert status.packages == ["linux-base", "linux-image-6.8.0-90-generic"]


@pytest.mark.parametrize("state", ["activating", "active", "deactivating"])
def test_package_work_in_progress_holds_the_reboot(host: _Host, state: str) -> None:
    # A running oneshot unit such as apt-daily-upgrade reports "activating".
    _require_reboot()
    host.apt_state = state
    status = reboot.get_reboot_status()
    assert not status.pending
    assert "being installed" in status.message


def test_a_held_dpkg_lock_holds_the_reboot(host: _Host) -> None:
    # apt run by hand, outside the apt units, holds the lock while it works.
    _require_reboot()
    assert reboot.get_reboot_status().pending
    with open(reboot._DPKG_LOCKS[0], "w") as f:
        fcntl.lockf(f, fcntl.LOCK_EX)
        status = reboot.get_reboot_status()
    assert status.required and not status.pending
    assert "being installed" in status.message
    assert reboot.get_reboot_status().pending


def test_half_installed_packages_hold_the_reboot(host: _Host) -> None:
    _require_reboot()
    host.audit = "The following packages are only half configured:\n linux-image-6.8.0-90-generic\n"
    status = reboot.get_reboot_status()
    assert status.required and not status.pending
    assert "not fully installed" in status.message


def test_reboot_records_itself_and_holds_the_next_one(host: _Host) -> None:
    _require_reboot()
    # The walk waits for the shutdown to stop it rather than returning, which would let its unit start openhost.
    with pytest.raises(_ShutDown):
        reboot.reboot_host()
    assert host.rebooted
    recorded = reboot._last_reboot()
    assert recorded is not None

    # The flag is set again (a package that sets it on every boot, say): no second reboot inside the interval.
    held = reboot.get_reboot_status()
    assert held.required and not held.pending
    assert "already rebooted" in held.message
    _record_reboot_at(datetime.datetime.now(datetime.UTC) - reboot.MIN_INTERVAL)
    assert reboot.get_reboot_status().pending


def test_reboot_that_never_starts_falls_back_but_still_counts(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    # Held off by an inhibitor past the wait, say: the walk starts openhost, but the reboot may still come.
    monkeypatch.setattr("openhost_system_agent.reboot.time.sleep", lambda _seconds: None)
    assert not reboot.reboot_host()
    assert reboot._last_reboot() is not None


@pytest.mark.parametrize("record", ["", "not a time", "2026-12-08T04:00:00"])
def test_damaged_record_still_holds_the_next_reboot(host: _Host, record: str) -> None:
    _require_reboot()
    path = reboot._last_reboot_path()
    path.parent.mkdir(parents=True)
    path.write_text(record)
    assert not reboot.get_reboot_status().pending
    # Its write time stands in for the reboot's.
    stale = (datetime.datetime.now(datetime.UTC) - reboot.MIN_INTERVAL).timestamp()
    os.utime(path, (stale, stale))
    assert reboot.get_reboot_status().pending


def test_unanswered_reboot_still_counts(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    def _hangs(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd == ["systemctl", "reboot"]:
            raise subprocess.TimeoutExpired(cmd, 60)
        return host.run(cmd, **kwargs)

    monkeypatch.setattr("openhost_system_agent.reboot.subprocess.run", _hangs)
    assert not reboot.reboot_host()
    assert reboot._last_reboot() is not None


def test_refused_reboot_is_not_recorded(host: _Host) -> None:
    host.reboot_returncode = 1
    assert not reboot.reboot_host()
    assert reboot._last_reboot() is None


def test_unrecordable_reboot_does_not_happen(host: _Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A file where the updater directory should be: the record can't be written, so the interval couldn't hold.
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    monkeypatch.setenv(updater_paths.DATA_DIR_ENV, str(blocker))
    assert not reboot.reboot_host()
    assert not host.rebooted
