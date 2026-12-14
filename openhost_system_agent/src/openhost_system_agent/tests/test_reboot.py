from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from openhost_system_agent import reboot
from openhost_system_agent.updater import paths as updater_paths
from openhost_system_agent.updater import progress

_REBOOT = ["systemctl", "start", "--no-block", "--job-mode=replace-irreversibly", "reboot.target"]

# Takes the lock in a separate process (POSIX locks never conflict within one), reports whether it got it, and holds
# it until stdin closes.
_LOCKER = """
import fcntl, sys
f = open(sys.argv[1], "w")
try:
    fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("locked", flush=True)
except OSError:
    print("busy", flush=True)
sys.stdin.read()
"""


class _Host:
    """Stands in for dpkg and systemctl, recording what was run."""

    def __init__(self) -> None:
        self.audit = ""
        self.dpkg_missing = False
        self.reboot_returncode = 0
        self.reboot_hangs = False
        self.calls: list[list[str]] = []

    def run(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd == ["dpkg", "--audit"]:
            if self.dpkg_missing:
                raise FileNotFoundError("dpkg")
            return subprocess.CompletedProcess(cmd, 0, stdout=self.audit, stderr="")
        if cmd == _REBOOT:
            if self.reboot_hangs:
                raise subprocess.TimeoutExpired(cmd, 60)
            return subprocess.CompletedProcess(cmd, self.reboot_returncode)
        raise AssertionError(f"unexpected command {cmd}")

    @property
    def rebooted(self) -> bool:
        return _REBOOT in self.calls


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Host]:
    monkeypatch.setenv(updater_paths.DATA_DIR_ENV, str(tmp_path / "data"))
    monkeypatch.setattr(reboot, "REBOOT_REQUIRED_PATH", tmp_path / "reboot-required")
    locks = (tmp_path / "lock-frontend", tmp_path / "lock")
    monkeypatch.setattr(reboot, "_DPKG_LOCKS", locks)
    fake = _Host()
    monkeypatch.setattr("openhost_system_agent.reboot.subprocess.run", fake.run)
    yield fake
    # A queued reboot keeps the locks for the life of the process; give them back.
    for fd in os.listdir("/proc/self/fd"):
        try:
            if Path(os.readlink(f"/proc/self/fd/{fd}")) in locks:
                os.close(int(fd))
        except OSError:
            pass


def _require_reboot() -> None:
    reboot.REBOOT_REQUIRED_PATH.write_text("*** System restart required ***\n")


def _holder(path: Path) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCKER, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout is not None and proc.stdout.readline().strip() == "locked"
    return proc


def _release(proc: subprocess.Popen[str]) -> None:
    proc.communicate("")


def _lockable(path: Path) -> bool:
    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCKER, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    out, _ = proc.communicate("")
    return out.strip() == "locked"


def _last_message() -> str:
    entries = progress.read_entries()
    return str(entries[-1]["message"]) if entries else ""


def test_no_flag_means_no_reboot(host: _Host) -> None:
    assert not reboot.reboot_pending()
    assert not reboot.reboot_if_safe()
    # Nothing on the host is consulted or locked when no package asked for a reboot.
    assert host.calls == []
    assert not reboot._DPKG_LOCKS[0].exists()


def test_flag_makes_a_reboot_pending(host: _Host) -> None:
    _require_reboot()
    assert reboot.reboot_pending()
    # The status check takes no locks.
    assert all(_lockable(path) for path in reboot._DPKG_LOCKS)


def test_reboot_is_queued_under_the_dpkg_locks(host: _Host) -> None:
    _require_reboot()
    assert reboot.reboot_if_safe()
    # Not `systemctl reboot`: logind may hold that for inhibitors and answer before the reboot is queued.
    assert host.rebooted
    assert "Rebooting" in _last_message()
    # Still held, so apt can't start an install before the shutdown.
    assert not any(_lockable(path) for path in reboot._DPKG_LOCKS)


@pytest.mark.parametrize("held", [0, 1])
def test_a_held_dpkg_lock_holds_the_reboot(host: _Host, held: int) -> None:
    # apt takes lock-frontend and then lock; dpkg run by itself takes only lock.
    _require_reboot()
    holder = _holder(reboot._DPKG_LOCKS[held])
    try:
        assert not reboot.reboot_if_safe()
        assert not host.rebooted
    finally:
        _release(holder)
    # Ours were given back.
    assert all(_lockable(path) for path in reboot._DPKG_LOCKS)
    assert reboot.reboot_if_safe()


def test_half_installed_packages_hold_the_reboot(host: _Host) -> None:
    _require_reboot()
    host.audit = "The following packages are only half configured:\n linux-image-6.8.0-90-generic\n"
    assert not reboot.reboot_pending()
    assert not reboot.reboot_if_safe()
    assert not host.rebooted
    assert all(_lockable(path) for path in reboot._DPKG_LOCKS)


def test_a_check_that_cannot_run_holds_the_reboot(host: _Host) -> None:
    _require_reboot()
    host.dpkg_missing = True
    assert not reboot.reboot_pending()
    assert not reboot.reboot_if_safe()
    assert not host.rebooted


@pytest.mark.parametrize("hangs", [False, True])
def test_refused_reboot_gives_the_locks_back(host: _Host, hangs: bool) -> None:
    _require_reboot()
    host.reboot_returncode = 1
    host.reboot_hangs = hangs
    assert not reboot.reboot_if_safe()
    assert all(_lockable(path) for path in reboot._DPKG_LOCKS)
