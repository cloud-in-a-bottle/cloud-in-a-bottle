# Debugging

When something is wrong and the dashboard isn't telling you enough.

## Where to start

| Symptom | Look at |
|---|---|
| Dashboard unreachable | `sudo systemctl status openhost`, then `sudo journalctl -u openhost -n 200` |
| An app won't build | `bottle app logs <app>` (the build log is the first half of it) |
| An app starts and dies, repeatedly | Memory. The default limit is 128 MB; `bottle app logs <app>` shows the exit, and the router logs an OOM warning |
| An app builds but 502s | The app's own container log, same command; check it binds the port from its manifest |
| Apps stopped on their own | Free disk. The [storage guard](../how_it_works/data.md#storage-guard) stops apps below 500 MB free |
| A domain has no certificate | `journalctl -u openhost -f` during acquisition; DNS-01 needs the zone delegated (see [Routing](../how_it_works/routing.md#tls-certificates)) |

## The service

Cloud in a Bottle runs as a single systemd unit, `openhost`, as the unprivileged `host` user.

```bash
sudo systemctl status openhost
sudo systemctl restart openhost
sudo journalctl -u openhost -f
```

| What | Where |
|---|---|
| Service | `openhost` (systemd) |
| Code | `/home/host/openhost` |
| Config | `/home/host/.openhost/local_compute_space/config.toml` |
| Data | `/home/host/.openhost/local_compute_space/`, see [Overview](../how_it_works/overview.md#on-the-machine) |

Config changes take effect on restart. Caddy and CoreDNS are children of this unit, so restarting it restarts them too.

## Logs

`bottle logs` and `journalctl -u openhost` cover the router; `bottle app logs <app>` covers one app. Which log holds what, and where the files live, is in [Logs](../how_it_works/logs.md).

## Diagnostics

```bash
bottle diagnostics              # instance-wide state, as JSON
bottle app diagnostics <app>    # one app
```

Both are meant to be pasted into an issue or handed to an agent.

## Getting a shell

The dashboard has one on the machine at `/terminal/`, which is the quickest way in when SSH isn't set up. Otherwise `bottle instance ssh`, or `ssh host@<your-domain>`. For a shell inside an app's container, `bottle app ssh <app>`.

## Locked out

The owner account is a bcrypt hash in the router's database, and there is no reset link. If you still have SSH access, set a new password directly:

```bash
cd /home/host/openhost
sudo -u host /home/host/.pixi/bin/pixi run python - <<'EOF'
import bcrypt, sqlite3
db = sqlite3.connect("/home/host/.openhost/local_compute_space/persistent_data/openhost/router.db")
db.execute("UPDATE users SET password_hash = ?", (bcrypt.hashpw(b"new-password-here", bcrypt.gensalt()).decode(),))
db.commit()
EOF
```

No restart is needed; the next login reads the new hash. Existing sessions and API tokens keep working, so revoke anything you don't recognise afterwards.

## Updating by hand

The update button on the dashboard's settings page is the normal path: it checks the configured git remote, pulls, runs any host-level migrations, syncs dependencies, and restarts. A progress page streams it, and a stand-in server holds ports 80 and 443 during the restart. When installed system updates (a new kernel, say) are waiting on a reboot, the update reboots the whole host instead of restarting; the progress page waits through it.

If the dashboard is unreachable, the same thing over SSH:

```bash
sudo openhost_system_agent update apply
```

### Ubuntu upgrades

Cloud in a Bottle needs a specific Ubuntu release (currently 26.04). An instance on an older one upgrades itself as part of an update: the update installs, the instance comes back, and Ubuntu then upgrades in the background. The dashboard and apps stay up while packages install, and go down briefly for one or two reboots. It takes 15 minutes or more, depending on the machine and its connection. Other updates wait until it is done.

SSH refuses new connections for several minutes partway through. **Don't reboot or power off the machine during the upgrade**; interrupting a package install can leave it unable to boot. Ubuntu can't be downgraded afterwards, so take a [backup](./backups.md) or a snapshot of the machine first if you want a way back.

If the upgrade fails, the dashboard's settings page says why, and the next update tries again. To follow it, or look into a failure:

```bash
journalctl -u openhost-os-upgrade -f
less /var/log/openhost-os-upgrade.log   # Ubuntu's upgrader
ls /var/log/dist-upgrade/
```

The upgrade turns off apt sources that don't come from Ubuntu. Packages installed from them stay, but get no more updates until you turn their sources back on in `/etc/apt/sources.list.d/`.
