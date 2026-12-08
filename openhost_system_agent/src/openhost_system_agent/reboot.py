from __future__ import annotations

import datetime
import subprocess
from pathlib import Path

from loguru import logger

from openhost_system_agent.protocol import RebootStatus
from openhost_system_agent.updater.paths import updater_dir

# Written by package scripts (a new kernel, libc, systemd...). unattended-upgrades installs such updates but never
# reboots, so the update walk reboots for them instead of its final restart. /run is a tmpfs, so the flag only ever
# describes updates installed since this boot.
REBOOT_REQUIRED_PATH = Path("/run/reboot-required")
REBOOT_REQUIRED_PKGS_PATH = Path("/run/reboot-required.pkgs")

# A floor between update reboots, so a package that sets the flag again on every
# boot costs at most one reboot per window rather than a loop.
MIN_INTERVAL = datetime.timedelta(hours=12)

# Package work in progress: rebooting under dpkg can leave a kernel without its initramfs.
_APT_UNITS = ("apt-daily.service", "apt-daily-upgrade.service")
# Both are oneshot units, which sit in "activating" for as long as they run, so `systemctl is-active` misses them.
_RUNNING_STATES = ("active", "activating", "deactivating", "reloading")


def _last_reboot_path() -> Path:
    return updater_dir() / "last-update-reboot"


def _last_reboot() -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(_last_reboot_path().read_text().strip())
    except (OSError, ValueError):
        return None


def _packages() -> list[str]:
    try:
        return sorted({line.strip() for line in REBOOT_REQUIRED_PKGS_PATH.read_text().splitlines() if line.strip()})
    except OSError:
        return []


def _package_work_in_progress() -> str | None:
    """Why packages aren't in a state to reboot into, or None when they are."""
    states = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", *_APT_UNITS],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split()
    if any(state in _RUNNING_STATES for state in states):
        return "package updates are being installed"
    audit = subprocess.run(["dpkg", "--audit"], capture_output=True, text=True, timeout=60)
    if audit.returncode != 0 or audit.stdout.strip():
        return "some packages are not fully installed"
    return None


def get_reboot_status(now: datetime.datetime | None = None) -> RebootStatus:
    if not REBOOT_REQUIRED_PATH.exists():
        return RebootStatus(required=False, pending=False, message="No reboot is needed.")
    packages = _packages()
    needed = "Installed updates need a reboot" + (f" ({', '.join(packages)})" if packages else "")
    now = now or datetime.datetime.now(datetime.UTC)
    last = _last_reboot()
    if last is not None and now - last < MIN_INTERVAL:
        return RebootStatus(
            required=True,
            pending=False,
            packages=packages,
            message=f"{needed}, but the host already rebooted for updates at {last}.",
        )
    blocker = _package_work_in_progress()
    if blocker is not None:
        return RebootStatus(required=True, pending=False, packages=packages, message=f"{needed}, but {blocker}.")
    return RebootStatus(required=True, pending=True, packages=packages, message=f"{needed}.")


def reboot_host() -> bool:
    """Ask systemd to reboot. Returns False (having rebooted nothing) if it refused.

    `systemctl reboot` returns once the reboot job is queued, irreversibly, so the apply unit's ExecStopPost start of
    openhost that follows is refused as conflicting with it rather than racing the shutdown.
    """
    path = _last_reboot_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.datetime.now(datetime.UTC).isoformat())
    except OSError as e:
        # Without the record the interval floor can't hold, so don't reboot.
        logger.warning(f"not rebooting: could not record the reboot at {path}: {e}")
        return False
    try:
        result = subprocess.run(["systemctl", "reboot"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"systemctl reboot failed: {e}")
        path.unlink(missing_ok=True)
        return False
    if result.returncode != 0:
        logger.warning(f"systemctl reboot exited {result.returncode}: {result.stderr.strip()}")
        path.unlink(missing_ok=True)
        return False
    return True
