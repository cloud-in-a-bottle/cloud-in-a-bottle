from __future__ import annotations

import fcntl
import subprocess
from pathlib import Path

import pytest

from openhost_system_agent import reboot


class _Host:
    """Stands in for dpkg and systemctl, recording what was run."""

    def __init__(self) -> None:
        self.audit = ""
        self.dpkg_missing = False
        self.reboot_returncode = 0
        self.calls: list[list[str]] = []

    def run(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd == ["dpkg", "--audit"]:
            if self.dpkg_missing:
                raise FileNotFoundError("dpkg")
            return subprocess.CompletedProcess(cmd, 0, stdout=self.audit, stderr="")
        if cmd[:2] == ["systemctl", "start"]:
            if self.reboot_returncode and kwargs.get("check"):
                raise subprocess.CalledProcessError(self.reboot_returncode, cmd, "", "refused")
            return subprocess.CompletedProcess(cmd, self.reboot_returncode, stdout="", stderr="")
        raise AssertionError(f"unexpected command {cmd}")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    monkeypatch.setattr(reboot, "REBOOT_REQUIRED_PATH", tmp_path / "reboot-required")
    lock = tmp_path / "lock-frontend"
    lock.write_text("")
    monkeypatch.setattr(reboot, "_DPKG_LOCKS", (lock, tmp_path / "missing-lock"))
    fake = _Host()
    monkeypatch.setattr("openhost_system_agent.reboot.subprocess.run", fake.run)
    return fake


def _require_reboot() -> None:
    reboot.REBOOT_REQUIRED_PATH.write_text("*** System restart required ***\n")


def test_no_flag_means_no_reboot(host: _Host) -> None:
    assert not reboot.reboot_pending()
    # Nothing on the host is consulted when no package asked for a reboot.
    assert host.calls == []


def test_flag_makes_a_reboot_pending(host: _Host) -> None:
    _require_reboot()
    assert reboot.reboot_pending()


def test_a_held_dpkg_lock_holds_the_reboot(host: _Host) -> None:
    # apt holds it while it installs, whether unattended-upgrades or someone over SSH started it.
    _require_reboot()
    with open(reboot._DPKG_LOCKS[0], "w") as f:
        fcntl.lockf(f, fcntl.LOCK_EX)
        assert not reboot.reboot_pending()
    assert reboot.reboot_pending()


def test_half_installed_packages_hold_the_reboot(host: _Host) -> None:
    _require_reboot()
    host.audit = "The following packages are only half configured:\n linux-image-6.8.0-90-generic\n"
    assert not reboot.reboot_pending()


def test_a_check_that_cannot_run_holds_the_reboot(host: _Host) -> None:
    _require_reboot()
    host.dpkg_missing = True
    assert not reboot.reboot_pending()


def test_reboot_is_queued_irreversibly_without_logind(host: _Host) -> None:
    reboot.reboot_host()
    # Not `systemctl reboot`: logind may hold that for inhibitors and answer before the reboot is queued.
    assert host.calls == [["systemctl", "start", "--no-block", "--job-mode=replace-irreversibly", "reboot.target"]]


def test_refused_reboot_raises(host: _Host) -> None:
    host.reboot_returncode = 1
    with pytest.raises(subprocess.CalledProcessError):
        reboot.reboot_host()
