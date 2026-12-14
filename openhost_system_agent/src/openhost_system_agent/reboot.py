from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path

from loguru import logger

from openhost_system_agent.updater import progress

# Written by package scripts (a new kernel, libc, systemd...). unattended-upgrades installs such updates but never
# reboots, so the update walk reboots for them instead of its final restart. /run is a tmpfs, so the flag only ever
# describes updates installed since this boot.
REBOOT_REQUIRED_PATH = Path("/run/reboot-required")

# Held by apt and dpkg for as long as they change packages, whether unattended-upgrades or someone over SSH started
# them: rebooting under dpkg can leave a kernel without its initramfs. Taken in apt's order.
_DPKG_LOCKS = (Path("/var/lib/dpkg/lock-frontend"), Path("/var/lib/dpkg/lock"))


def _packages_broken() -> bool:
    audit = subprocess.run(["dpkg", "--audit"], capture_output=True, text=True, timeout=60)
    return audit.returncode != 0 or bool(audit.stdout.strip())


def reboot_pending() -> bool:
    """Whether installed updates are waiting on a reboot into fully installed packages.

    Takes no locks, so it is safe to ask at any time; reboot_if_safe asks again under the dpkg locks before rebooting.
    A check that can't run counts as no.
    """
    if not REBOOT_REQUIRED_PATH.exists():
        return False
    try:
        broken = _packages_broken()
    except (OSError, subprocess.SubprocessError) as e:
        logger.info(f"installed updates need a reboot, but the package state could not be checked: {e}")
        return False
    if broken:
        logger.info("installed updates need a reboot, but some packages are not fully installed")
        return False
    return True


def reboot_if_safe() -> bool:
    """Reboot if installed updates need it and no package work is underway. True once the reboot is queued.

    The dpkg locks are taken, not just checked, so apt can't start an install between the check and the reboot; one
    that tries fails to start, which is harmless. They stay held until this process exits, after the reboot is queued,
    when systemd already refuses to start new units. reboot.target is started directly rather than through
    `systemctl reboot`, which asks logind: logind can hold the reboot for delay inhibitors and answer before it is
    queued, and the apply unit's ExecStopPost would then start openhost ahead of it. Once this job is queued, that start
    is refused as conflicting with it.
    """
    if not REBOOT_REQUIRED_PATH.exists():
        return False
    fds: list[int] = []
    rebooting = False
    try:
        for path in _DPKG_LOCKS:
            fds.append(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
            fcntl.lockf(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        logger.info(f"installed updates need a reboot, but package updates are being installed ({e})")
    else:
        if reboot_pending():
            # Not terminal: like the restart's, the compute_space that boots next appends "done".
            progress.record(
                progress.Phase.RESTARTING, "Update complete. Rebooting to finish installing system updates\u2026"
            )
            # Not captured, so systemctl's own error reaches the journal.
            try:
                result = subprocess.run(
                    ["systemctl", "start", "--no-block", "--job-mode=replace-irreversibly", "reboot.target"],
                    timeout=60,
                )
                rebooting = result.returncode == 0
                failure = f"systemctl exited {result.returncode}"
            except (OSError, subprocess.SubprocessError) as e:
                failure = str(e)
            if not rebooting:
                logger.warning(f"could not reboot ({failure}); starting openhost instead")
    finally:
        if not rebooting:
            for fd in fds:
                os.close(fd)
    return rebooting
