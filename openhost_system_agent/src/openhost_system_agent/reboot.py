from __future__ import annotations

import datetime
import os
import subprocess
import time
from pathlib import Path

from loguru import logger

from openhost_system_agent.protocol import RebootStatus
from openhost_system_agent.updater.paths import updater_dir

# Written by package scripts (a new kernel, libc, systemd...). unattended-upgrades installs such updates but never
# reboots, so the update walk reboots for them instead of its final restart. /run is a tmpfs, so the flag only ever
# describes updates installed since this boot.
REBOOT_REQUIRED_PATH = Path("/run/reboot-required")
REBOOT_REQUIRED_PKGS_PATH = Path("/run/reboot-required.pkgs")

# A floor between update reboots, so a package that sets the flag again on every boot costs at most one reboot per window
# rather than a loop.
MIN_INTERVAL = datetime.timedelta(hours=12)
# How long a requested reboot may take to stop the update walk before it counts as not happening. Far longer than
# logind's delay-inhibitor limit (InhibitDelayMaxSec, 30s on Ubuntu).
SHUTDOWN_WAIT = datetime.timedelta(minutes=5)

# Package work in progress: rebooting under dpkg can leave a kernel without its initramfs.
_APT_UNITS = ("apt-daily.service", "apt-daily-upgrade.service")
# Both are oneshot units, which sit in "activating" for as long as they run, so `systemctl is-active` misses them.
_RUNNING_STATES = ("active", "activating", "deactivating", "reloading")
# Held by apt and dpkg for as long as they change packages, however they were started. Read from /proc/locks rather
# than by taking them, which could make a starting apt fail.
_DPKG_LOCKS = (Path("/var/lib/dpkg/lock-frontend"), Path("/var/lib/dpkg/lock"))
_PROC_LOCKS = Path("/proc/locks")


def _last_reboot_path() -> Path:
    return updater_dir() / "last-update-reboot"


def _last_reboot() -> datetime.datetime | None:
    path = _last_reboot_path()
    try:
        text = path.read_text().strip()
    except FileNotFoundError:
        return None
    try:
        recorded = datetime.datetime.fromisoformat(text)
    except ValueError:
        recorded = None
    if recorded is not None and recorded.tzinfo is not None:
        return recorded
    # A damaged record still marks a reboot: fall back to when it was written, so the interval floor holds.
    return datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.UTC)


def _packages() -> list[str]:
    try:
        return sorted({line.strip() for line in REBOOT_REQUIRED_PKGS_PATH.read_text().splitlines() if line.strip()})
    except OSError:
        return []


def _dpkg_locked() -> bool:
    ids = set()
    for path in _DPKG_LOCKS:
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        # /proc/locks names a file as MAJOR:MINOR:INODE, the device numbers in two-digit hex.
        ids.add(f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}")
    return any(field in ids for line in _PROC_LOCKS.read_text().splitlines() for field in line.split())


def _package_work_in_progress() -> str | None:
    """Why packages aren't in a state to reboot into, or None when they are."""
    states = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", *_APT_UNITS],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split()
    if any(state in _RUNNING_STATES for state in states) or _dpkg_locked():
        return "package updates are being installed"
    audit = subprocess.run(["dpkg", "--audit"], capture_output=True, text=True, timeout=60)
    if audit.returncode != 0 or audit.stdout.strip():
        return "some packages are not fully installed"
    return None


def get_reboot_status() -> RebootStatus:
    if not REBOOT_REQUIRED_PATH.exists():
        return RebootStatus(required=False, pending=False, message="No reboot is needed.")
    packages = _packages()
    needed = "Installed updates need a reboot" + (f" ({', '.join(packages)})" if packages else "")
    last = _last_reboot()
    if last is not None and datetime.datetime.now(datetime.UTC) - last < MIN_INTERVAL:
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
    """Ask systemd to reboot and wait for the shutdown to stop this process. Returns False if no reboot happened.

    `systemctl reboot` can return before the shutdown is queued: logind holds it while delay inhibitors (such as
    unattended-upgrades' shutdown hook) finish. Returning then would end the apply unit, whose ExecStopPost would start
    openhost ahead of the reboot, so wait here until the shutdown stops the unit.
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
    except subprocess.TimeoutExpired:
        # The reboot may have been queued all the same, so keep the record.
        logger.warning("systemctl reboot did not answer; starting openhost instead")
        return False
    except OSError as e:
        logger.warning(f"systemctl reboot failed: {e}")
        path.unlink(missing_ok=True)
        return False
    if result.returncode != 0:
        logger.warning(f"systemctl reboot exited {result.returncode}: {result.stderr.strip()}")
        path.unlink(missing_ok=True)
        return False
    time.sleep(SHUTDOWN_WAIT.total_seconds())
    # Keep the record: the reboot may still come, and the interval floor must count it.
    logger.warning(f"the reboot did not start within {SHUTDOWN_WAIT}; starting openhost instead")
    return False
