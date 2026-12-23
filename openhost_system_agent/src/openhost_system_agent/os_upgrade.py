from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from loguru import logger

from openhost_system_agent.migrations.helpers import get_host_uid
from openhost_system_agent.migrations.helpers import run_apt_get
from openhost_system_agent.reboot import REBOOT_REQUIRED_PATH
from openhost_system_agent.reboot import packages_broken
from openhost_system_agent.reboot import reboot_if_safe

REQUIRED_UBUNTU = "26.04"

OS_UPGRADE_UNIT = "openhost-os-upgrade.service"
_OS_RELEASE_PATH = Path("/etc/os-release")
_UNIT_PATH = Path("/etc/systemd/system") / OS_UPGRADE_UNIT
_ERROR_PATH = Path("/etc/openhost/os-upgrade-error")
_LOG_PATH = Path("/var/log/openhost-os-upgrade.log")
_RELEASE_UPGRADES_PATH = Path("/etc/update-manager/release-upgrades")
_ACTIVE_STATES = ("active", "activating", "deactivating", "reloading")

# These take the dpkg lock on their own schedule, which would make the release upgrader give up.
_APT_UNITS = ("apt-daily.timer", "apt-daily-upgrade.timer", "unattended-upgrades.service")

_ENTRYPOINT = (
    "import sys; sys.argv=['openhost_system_agent','os-upgrade','run']; "
    "from openhost_system_agent.cli import main; main()"
)


class UbuntuUpgradeRequiredError(RuntimeError):
    """The host must finish upgrading Ubuntu before its migrations can continue."""


def ubuntu_version() -> str:
    # Not platform.freedesktop_os_release: it caches, and the version changes while this process runs.
    for line in _OS_RELEASE_PATH.read_text().splitlines():
        key, _, value = line.partition("=")
        if key == "VERSION_ID":
            return shlex.split(value)[0]
    raise RuntimeError(f"{_OS_RELEASE_PATH} has no VERSION_ID")


def require_ubuntu_upgraded() -> None:
    version = ubuntu_version()
    if version != REQUIRED_UBUNTU:
        raise UbuntuUpgradeRequiredError(f"This host runs Ubuntu {version}; Ubuntu {REQUIRED_UBUNTU} is required.")
    # The version changes early in the upgrade, so an interrupted one can already report the new release.
    if packages_broken():
        raise UbuntuUpgradeRequiredError(f"The upgrade to Ubuntu {REQUIRED_UBUNTU} has not finished.")


def os_upgrade_is_running() -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=ActiveState", "--value", OS_UPGRADE_UNIT],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() in _ACTIVE_STATES


def os_upgrade_error() -> str | None:
    """Why the last attempt failed, or None if it didn't or a new one is underway."""
    try:
        return _ERROR_PATH.read_text().strip() or None
    except FileNotFoundError:
        return None


def _unit_file() -> str:
    # Enabled until the upgrade is over, so every reboot along the way resumes it. No time limit: killing dpkg partway
    # can leave a host that doesn't boot. Type=exec, so booting doesn't wait for it.
    return f"""\
# Managed by Cloud in a Bottle; do not edit by hand.
[Unit]
Description=Cloud in a Bottle Ubuntu upgrade
After=network-online.target openhost.service
Wants=network-online.target

[Service]
Type=exec
Environment=HOME=/root
ExecStart={sys.executable} -c "{_ENTRYPOINT}"

[Install]
WantedBy=multi-user.target
"""


def _systemctl(*args: str, check: bool = True) -> None:
    subprocess.run(["systemctl", *args], check=check, timeout=120)


def start_os_upgrade() -> None:
    logger.info(f"starting the upgrade to Ubuntu {REQUIRED_UBUNTU}")
    _ERROR_PATH.unlink(missing_ok=True)
    _UNIT_PATH.write_text(_unit_file())
    _systemctl("daemon-reload")
    _systemctl("enable", OS_UPGRADE_UNIT)
    _systemctl("start", "--no-block", OS_UPGRADE_UNIT)


def _repair_and_update_packages() -> None:
    subprocess.run(["dpkg", "--force-confdef", "--force-confold", "--configure", "-a"], check=True)
    lock_wait = ("-o", "DPkg::Lock::Timeout=600")
    run_apt_get(*lock_wait, "update", "-qq")
    run_apt_get(*lock_wait, "install", "-y", "-qq", "--fix-broken")
    # The release upgrader refuses to start while any update is pending.
    run_apt_get(*lock_wait, "full-upgrade", "-y", "-qq")


def _upgrade_release() -> None:
    run_apt_get("install", "-y", "-qq", "ubuntu-release-upgrader-core")
    # Some providers' images set Prompt=never, which hides the new release.
    _RELEASE_UPGRADES_PATH.write_text("[DEFAULT]\nPrompt=lts\n")
    logger.info(f"upgrading Ubuntu {ubuntu_version()} to {REQUIRED_UBUNTU}; output is in {_LOG_PATH}")
    with _LOG_PATH.open("a") as log:
        subprocess.run(
            ["do-release-upgrade", "--mode=server", "--frontend=DistUpgradeViewNonInteractive"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,  # judged by the resulting version instead
        )
    if ubuntu_version() != REQUIRED_UBUNTU:
        raise RuntimeError(f"The upgrade to Ubuntu {REQUIRED_UBUNTU} did not go through; see {_LOG_PATH}")
    _repair_and_update_packages()
    REBOOT_REQUIRED_PATH.touch()


def advance_os_upgrade() -> bool:
    """Take the upgrade as far as it goes on this boot. True once finished, False if a reboot is queued to continue.

    The router and apps keep running throughout, so the reboots are the only downtime.
    """
    # Otherwise needrestart restarts the router, and this unit, whenever a library they use is replaced.
    os.environ["NEEDRESTART_SUSPEND"] = "1"
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    _systemctl("stop", *_APT_UNITS, check=False)
    try:
        _repair_and_update_packages()
        finished = not REBOOT_REQUIRED_PATH.exists() and ubuntu_version() == REQUIRED_UBUNTU
        if not finished:
            if not REBOOT_REQUIRED_PATH.exists():
                _upgrade_release()
            if not reboot_if_safe():
                raise RuntimeError("Ubuntu needs a reboot to continue upgrading, but it could not be started.")
            return False
    except BaseException:
        _systemctl("start", *_APT_UNITS, check=False)
        raise
    _systemctl("start", *_APT_UNITS, check=False)
    return True


def wait_for_podman(timeout: float = 120.0) -> None:
    """Wait until podman's first start since boot is over, so that stopping openhost is safe.

    Podman keeps a pause process that all containers depend on. Until podman has moved it to a scope of its own,
    stopping openhost kills it, and podman then fails until the next reboot.
    """
    pid_file = Path(f"/run/user/{get_host_uid()}/libpod/tmp/pause.pid")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if "podman-pause" in Path(f"/proc/{int(pid_file.read_text())}/cgroup").read_text():
                return
        except (OSError, ValueError):
            pass  # not started yet
        time.sleep(1)
    logger.warning("podman did not start in time; continuing without it")


def finish_os_upgrade(error: str | None = None) -> None:
    """Stop resuming on boot. After an error, the next update walk starts another attempt."""
    if error is not None:
        _ERROR_PATH.write_text(error + "\n")
    _systemctl("disable", OS_UPGRADE_UNIT)
