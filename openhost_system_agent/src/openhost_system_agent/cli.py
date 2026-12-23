from __future__ import annotations

import json
import sys
from typing import Annotated

import attr
import attrs
import cappa

from openhost_system_agent.detach import reset_openhost_start_limit
from openhost_system_agent.migrations.runner import apply_system_migrations
from openhost_system_agent.migrations.runner import start_migration_log
from openhost_system_agent.os_upgrade import advance_os_upgrade
from openhost_system_agent.os_upgrade import finish_os_upgrade
from openhost_system_agent.os_upgrade import os_upgrade_error
from openhost_system_agent.os_upgrade import os_upgrade_is_running
from openhost_system_agent.os_upgrade import wait_for_podman
from openhost_system_agent.reboot import reboot_pending
from openhost_system_agent.status import get_migration_status
from openhost_system_agent.swap import get_swap_status
from openhost_system_agent.swap import resize_swapfile
from openhost_system_agent.update import fetch_updates
from openhost_system_agent.update import get_remote_info
from openhost_system_agent.update import set_prereleases
from openhost_system_agent.update import set_remote_url
from openhost_system_agent.update import show_diff
from openhost_system_agent.update import start_apply
from openhost_system_agent.updater.launcher import launch_updater
from openhost_system_agent.updater.launcher import stop_updater
from openhost_system_agent.updater.paths import clear_token
from openhost_system_agent.updater.paths import primary_tls_paths
from openhost_system_agent.updater.paths import write_token
from openhost_system_agent.updater.progress import mark_boot_complete
from openhost_system_agent.updater.progress import record_failure_if_not_terminal
from openhost_system_agent.updater.progress import reset_progress
from openhost_system_agent.updater.server import run as run_updater_server


def _output(obj: object) -> None:
    print(json.dumps(attr.asdict(obj)))  # type: ignore[arg-type]


def _error(msg: str) -> None:
    print(json.dumps({"ok": False, "error": msg}))
    raise SystemExit(1)


@cappa.command(name="update", help="Manage code updates and system migrations.")
@attrs.define
class UpdateCmd:
    @cappa.command(name="fetch", help="Fetch latest code from remote.")
    def fetch(self) -> None:
        try:
            _output(fetch_updates())
        except Exception as e:
            _error(str(e))

    @cappa.command(name="show-diff", help="Show pending changes between HEAD and remote.")
    def show_diff(self) -> None:
        try:
            _output(show_diff())
        except Exception as e:
            _error(str(e))

    @cappa.command(name="apply", help="Apply pending update: stop openhost, checkout, migrate, install, start again.")
    def apply(
        self,
        wait: Annotated[
            bool,
            cappa.Arg(long=True, help="Block until the detached walk finishes and fail if it did."),
        ] = False,
    ) -> None:
        # Returns as soon as systemd accepts the job, so by default this exits
        # while the update runs and the caller follows the progress log.
        try:
            start_apply(wait=wait)
        except Exception as e:
            _error(str(e))
        print(json.dumps({"ok": True, "detached": True, "waited": wait}))

    @cappa.command(
        name="migrate", help="Apply pending system migrations for the current checkout (no fetch/checkout/restart)."
    )
    def migrate(self) -> None:
        # Deployments with code already at the target use the same migration runner
        # as the apply walk. The caller must stop the router before invoking it.
        try:
            print(json.dumps({"ok": True, "applied": apply_system_migrations()}))
        except Exception as e:
            _error(str(e))

    @cappa.command(
        name="start-migration-log",
        help="Start the system migration log on a newly provisioned host (does nothing if it already exists).",
    )
    def start_log(self) -> None:
        try:
            _output(start_migration_log())
        except Exception as e:
            _error(str(e))

    @cappa.command(name="set-remote", help="Set the git remote URL.")
    def set_remote(
        self,
        url: Annotated[str, cappa.Arg(help="Git remote URL")],
    ) -> None:
        try:
            _output(set_remote_url(url))
        except Exception as e:
            _error(str(e))

    @cappa.command(name="set-prereleases", help="Opt in to or out of release-candidate updates on the tags channel.")
    def set_prereleases(
        self,
        state: Annotated[str, cappa.Arg(choices=["on", "off"], help="'on' to receive release candidates")],
    ) -> None:
        try:
            _output(set_prereleases(state == "on"))
        except Exception as e:
            _error(str(e))

    @cappa.command(name="get-remote", help="Get the current git remote URL and ref.")
    def get_remote(self) -> None:
        try:
            _output(get_remote_info())
        except Exception as e:
            _error(str(e))


@cappa.command(name="status", help="Check system migration status, and whether a reboot is pending.")
@attrs.define
class StatusCmd:
    def __call__(self) -> None:
        _output(
            attr.evolve(
                get_migration_status(),
                reboot_pending=reboot_pending(),
                os_upgrade_running=os_upgrade_is_running(),
                os_upgrade_error=os_upgrade_error(),
            )
        )


@cappa.command(name="os-upgrade", help="Upgrade the host's Ubuntu release (internal; run by its own unit).")
@attrs.define
class OsUpgradeCmd:
    @cappa.command(name="run", help="Continue the upgrade, across reboots, then resume the update walk.")
    def run(self) -> None:
        try:
            finished = advance_os_upgrade()
        except Exception as e:
            finish_os_upgrade(error=str(e))
            _error(str(e))
        if finished:
            finish_os_upgrade()
            wait_for_podman()
            start_apply(finishing_os_upgrade=True)


@cappa.command(name="swap", help="Manage the host swap file.")
@attrs.define
class SwapCmd:
    @cappa.command(name="get", help="Report the swap file's size and whether it is active.")
    def get(self) -> None:
        try:
            _output(get_swap_status())
        except Exception as e:
            _error(str(e))

    @cappa.command(name="set", help="Resize the swap file (GiB; 0 disables swap).")
    def set(
        self,
        size_gib: Annotated[int, cappa.Arg(help="Swap size in GiB (0 disables swap)")],
    ) -> None:
        try:
            _output(resize_swapfile(size_gib))
        except Exception as e:
            _error(str(e))


@cappa.command(name="service", help="Manage the Cloud in a Bottle system service.")
@attrs.define
class ServiceCmd:
    @cappa.command(name="reset-start-limit", help="Prepare the service for an intentional restart.")
    def reset_start_limit(self) -> None:
        try:
            reset_openhost_start_limit()
        except Exception as e:
            _error(str(e))
        print(json.dumps({"ok": True}))


@cappa.command(name="updater", help="Seamless-update downtime server (internal; launched by compute_space).")
@attrs.define
class UpdaterCmd:
    @cappa.command(name="launch", help="Launch the detached updater mini-server (survives the compute_space restart).")
    def launch(self) -> None:
        print(json.dumps({"ok": True, "launched": launch_updater()}))

    @cappa.command(
        name="serve", help="Run the updater mini-server in the foreground (invoked inside the transient unit)."
    )
    def serve(self) -> None:
        paths = primary_tls_paths()
        run_updater_server(*(paths or (None, None)))

    @cappa.command(name="stop", help="Stop the detached updater, releasing 80/443 (called before Caddy starts).")
    def stop(self) -> None:
        stop_updater()
        print(json.dumps({"ok": True}))

    @cappa.command(name="set-token", help="Persist the update token so the updater can auth the owner tab.")
    def set_token(self, token: Annotated[str, cappa.Arg(help="Opaque update token minted by compute_space")]) -> None:
        # Reset synchronously before the browser can poll /updates, so its first
        # poll can't see the PREVIOUS run's terminal "done" entry.
        reset_progress()
        write_token(token)
        print(json.dumps({"ok": True}))

    @cappa.command(name="clear-token", help="Remove the update token (e.g. after a failed apply).")
    def clear_token(self) -> None:
        clear_token()
        print(json.dumps({"ok": True}))

    @cappa.command(
        name="mark-booted",
        help="Finalize the progress log after a restart (root fallback when the log predates host ownership).",
    )
    def mark_booted(self) -> None:
        print(json.dumps({"ok": mark_boot_complete()}))

    @cappa.command(
        name="fail",
        help="Record a terminal 'failed' progress entry unless the log already ended (root fallback).",
    )
    def fail(self, message: Annotated[str, cappa.Arg(help="Human-readable failure message")]) -> None:
        print(json.dumps({"ok": record_failure_if_not_terminal(message)}))


@cappa.command(
    name="openhost_system_agent",
    help="Cloud in a Bottle system agent — host-level updates and migrations.",
)
@attrs.define
class SystemAgent:
    subcommand: cappa.Subcommands[UpdateCmd | StatusCmd | OsUpgradeCmd | SwapCmd | ServiceCmd | UpdaterCmd]


def main() -> None:
    if len(sys.argv) == 1:
        sys.argv.append("--help")
    cappa.invoke(SystemAgent, color=False)
