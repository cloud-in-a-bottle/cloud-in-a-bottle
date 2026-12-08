from __future__ import annotations

import os
import subprocess
from pathlib import Path

from loguru import logger

# Written by package scripts (a new kernel, libc, systemd...). unattended-upgrades installs such updates but never
# reboots, so the update walk reboots for them instead of its final restart. /run is a tmpfs, so the flag only ever
# describes updates installed since this boot.
REBOOT_REQUIRED_PATH = Path("/run/reboot-required")

# Held by apt and dpkg for as long as they change packages, whether unattended-upgrades or someone over SSH started
# them: rebooting under dpkg can leave a kernel without its initramfs. Read from /proc/locks rather than by taking
# them, which could make a starting apt fail.
_DPKG_LOCKS = (Path("/var/lib/dpkg/lock-frontend"), Path("/var/lib/dpkg/lock"))
_PROC_LOCKS = Path("/proc/locks")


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


def _reason_to_wait() -> str | None:
    audit = subprocess.run(["dpkg", "--audit"], capture_output=True, text=True, timeout=60)
    if audit.returncode != 0 or audit.stdout.strip():
        return "some packages are not fully installed"
    # Last, so the lock is read as close to the reboot as it can be.
    if _dpkg_locked():
        return "package updates are being installed"
    return None


def reboot_pending() -> bool:
    """Whether installed updates are waiting on a reboot that nothing holds up.

    A check that can't run counts as a hold, so neither the host reboots nor the update fails on it.
    """
    if not REBOOT_REQUIRED_PATH.exists():
        return False
    try:
        reason = _reason_to_wait()
    except (OSError, subprocess.SubprocessError) as e:
        reason = f"the package state could not be checked ({e})"
    if reason is not None:
        logger.info(f"installed updates need a reboot, but {reason}")
        return False
    return True


def reboot_host() -> None:
    """Queue the reboot, irreversibly. Raises if systemd refuses it.

    reboot.target is started directly rather than through `systemctl reboot`, which asks logind: logind can hold the
    reboot for delay inhibitors and answer before it is queued, and the apply unit's ExecStopPost would then start
    openhost ahead of it. Once this job is queued, that start is refused as conflicting with it. Units still stop as
    they would on any shutdown, unattended-upgrades waiting for its own run to finish included.
    """
    subprocess.run(
        ["systemctl", "start", "--no-block", "--job-mode=replace-irreversibly", "reboot.target"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
