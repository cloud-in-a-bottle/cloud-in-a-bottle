# System Migrations

System migrations modify host-level state (apt packages, systemd units, toolchain versions, sysctls, etc.) that can't
be managed through normal code deploys. They run as root via `sudo openhost_system_agent update apply`.

## How an update works

Updates are **tag-based**: by default hosts update to the latest semver tag, not the latest commit. When a host is
behind, it walks forward through intermediate tags one at a time:

```
for each tag after current, up to the destination:
    checkout tag → run that tag's apply_after_checkout.py →
    migrations → pixi install
finally: restart openhost (or reboot the host, when installed packages need it)
```

The **destination** is normally the latest release tag. A host can instead be pinned to a specific branch or commit
(the **target ref**) — see "Pinning to a target ref" below. When pinned, the release tags are still walked as
stepping stones (only those the target contains), and the pinned ref is the final hop.

On the tags channel, owners can opt in to release candidates (`vX.Y.Z-rc.N`). The walk applies newer stable releases
first, then takes one final hop to the newest candidate if it is newer. Candidates are never stepping stones, even
between two candidates. Opting out while on a candidate holds that version until a newer stable release arrives.

Running each step under the checked-out tag's code is the critical design choice. This means:

- Each tag's code controls its own migration + install sequence.
- Migrations run *before* `pixi install`, so a toolchain upgrade (like pixi) takes effect before deps are installed and
  the lockfile format can change in the same release.

`update apply` execs into `apply_after_checkout.py` and never returns a result: on success it restarts openhost so the
new code takes over (which may kill the apply process itself — that's fine, systemd completes the restart), or reboots
the host instead when installed packages are waiting on a reboot (see reboot.py); on
failure it exits non-zero with the error on stderr. The freshly-started compute_space reads the migration log to see
what happened.

## Writing a migration

All system migrations run through `apply_system_migrations`, which checks that `openhost.service` is stopped before each pending migration and records successful versions in the migration log. Ansible and local provisioning invoke the same runner through `openhost_system_agent update migrate` after stopping the service and before starting it. Router startup does not apply system migrations.

1. Create `migrations/versions/v{NNNN}_{name}.py`:

```python
from openhost_system_agent.migrations.base import SystemMigration

class Migration{NNNN}{Name}(SystemMigration):
    version = {NNNN}

    def up(self) -> None:
        # idempotent host-level changes here
        ...
```

2. Register it in `migrations/registry.py` (append to `REGISTRY`).

3. Migrations must be **idempotent** — safe to re-run if a previous attempt failed partway through and is retried.

4. Versions must be **contiguous** starting at 2 (v1 is the baseline that earlier ansible setups recorded on every new host).

5. Make the same change in the ansible setup. A newly provisioned host starts its log at the latest version (`update start-migration-log`, run by ansible), so it never runs any migration: ansible alone must leave it in the state every migration produces.

## The stepping-stone guarantee

The tag walk ensures a host that has been offline for a long time can catch up safely by walking through each
intermediate stable release rather than jumping straight to the latest. Release candidates are skipped: every
candidate and the eventual stable release must also support being reached directly from the previous stable release.

### The algorithm

1. `apply_update` fetches tags, finds the next step toward the destination (`_next_step`), checks it out, and launches
   `apply_after_checkout.py`.
2. `apply_after_checkout.py` runs migrations → pixi install at that tag's code.
3. It then asks `_next_step` for the next ref. If there is one, it checks it out and `os.execv`s into itself —
   replacing the process with that ref's code.
4. This repeats until `_next_step` returns `None` (the destination is reached). Then it restarts openhost, or reboots the
   host when installed packages need it, and the host is up to date.

`_next_step` walks the release tags in ascending order, then (if a target ref is pinned) hops to the target as the
final step. It is careful to (a) treat "already on the target commit" as terminal *before* walking tags, and (b) only
step through tags that are ancestors of the pinned target. Without both, a target that does not contain the newest tag
(a branch cut from an older release, or a rollback pin) would oscillate forever between the newest tag and the target.

Because each checked-out release controls the rest of the walk, stable releases published after adding RC support
must retain that support. A higher-version stable built from older, pre-RC code can stop before the final candidate
hop. To test through such a release, explicitly pin the candidate, apply it, then return to the tags channel.

## Ubuntu release upgrades

Migration 16 only succeeds on Ubuntu 26.04 with every package fully installed, so **every later migration can assume 26.04**. A release upgrade needs reboots and can outlast the walk's time limit, so the walk doesn't run it:

1. On an older release the migration raises `UbuntuUpgradeRequiredError`. The walk stops at that ref, installs its dependencies, starts openhost again, and starts `openhost-os-upgrade.service` (see os_upgrade.py). Nothing is recorded as failed.
2. That unit installs pending updates, reboots if they need it, runs Ubuntu's release upgrader, and reboots again. It has no time limit, and stays enabled so that each boot continues where the last one stopped. The router and apps keep running except during the reboots. Other updates are refused meanwhile.
3. Once on the new release it disables itself and starts the walk again, which passes the migration and carries on through later refs.

After a failure the unit disables itself and the dashboard shows the error. The next update, scheduled or manual, tries again. Output of the release upgrader is in `/var/log/openhost-os-upgrade.log` and `/var/log/dist-upgrade/`.

For the next Ubuntu release, raise `REQUIRED_UBUNTU`, and add a migration that checks it like migration 16 does. Hosts still on an older release then upgrade when they reach either migration.

## Pinning to a target ref

By default the destination is the latest release tag. To follow a branch instead, append `#<branch>` to the remote URL (e.g. via `update set-remote` or the dashboard): `https://github.com/cloud-in-a-bottle/cloud-in-a-bottle#my-branch`. To pin a fixed tag or commit, append `@<ref>`: `https://github.com/cloud-in-a-bottle/cloud-in-a-bottle@v1.2.3`. `set-remote` rejects a branch after `@` and a non-branch after `#`, so the two can't be confused.

Both persist `openhost.target-ref` in git config. Updates then walk the release tags the target contains as stepping stones and end on the target instead of the latest tag. Because `origin/<ref>` is resolved first, a branch target follows its tip and a tag or commit stays put; that is also how `get-remote` tells the two apart. Passing a URL with no `#<branch>` or `@<ref>` clears the target and restores latest-tag behavior. Scheduled automatic updates (configured in the dashboard) only run in that latest-tag mode.

Because the pin is persisted, be careful not to round-trip a resolved ref (like the current tag) back into the remote
URL — doing so would pin the host to that tag and freeze it there.

## What to be aware of

### Migrations run before `pixi install`, with a restricted import surface

Migrations run *before* this tag's `pixi install`, so the env still holds the *previously installed* ref's dependencies. A
migration may only use:
- Python stdlib and `subprocess` (the normal way to do host-level work)
- Packages already installed in the previous env (attr, loguru, and anything else in its lockfile)

For candidate and stable-release migrations, an earlier candidate's lockfile is not a guaranteed previous env: hosts
may skip every candidate. A dependency introduced only in an earlier candidate cannot be assumed installed.

This is rarely a constraint — migrations change host state (apt, sysctls, systemd, files) via `subprocess`, not the
project's Python deps. Note that `registry.py` imports every migration module at startup, so a migration module must
not import a new dependency at module top level either.

If a migration genuinely needs a new dependency from this tag's lockfile, run `subprocess.run([PIXI_BIN, "install"])`
at the top of its `up()` first. (Adding the dependency in a *prior* release so it's already installed is cleaner when
possible.)

### No `down()` migrations

Migrations are forward-only. Host state (apt packages, systemd units, sysctls) rarely reverses cleanly. Rely on
idempotency and retry to converge. If a migration is wrong, write a new migration that fixes it.

### Migration log

Applied migrations are tracked in `/etc/openhost/migrations.jsonl` — one JSON line per attempt (success or failure).
The host's current version is the highest successful entry. Failed entries are logged but don't advance the version, so
retries pick up from the last success.

### Git remote URL changes

If the openhost repo moves to a new GitHub org or URL, GitHub's
[repository redirects](https://github.blog/news-insights/product-news/repository-redirects-are-here/) handle HTTPS
clones automatically — old URLs redirect to the new location indefinitely. So for hosts using HTTPS remotes (the
default), a rename is transparent: `git fetch` follows the redirect without any migration.
