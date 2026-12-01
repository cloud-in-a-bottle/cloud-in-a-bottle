# Using your instance

Everything day to day happens in the dashboard at `https://<your-domain>/`. This page is the tour: what is there, what came preinstalled, and how to put your own things on it.

## The dashboard

| Page | What it is |
|---|---|
| **Dashboard** | Every app, its status, and a link into each one |
| **Catalog** and **Deploy app** | The two ways to install something |
| **Settings** | Your account, API tokens, domains, archive storage, updates |
| **System info** | Memory, disk and per-app resource use, plus a full diagnostics dump |
| **Terminal** | A shell on the machine, in the browser |
| **Docs** | This manual, served from the version you are running |

An app's "detail" page has its logs, its resource use, the paths it declared, and the buttons to reload, stop or remove it.

## Default Apps

A new instance installs a handful of apps at setup:

| App | What it is for |
|---|---|
| **Catalog** | Browse apps and install them in a click |
| **Backup** | Encrypted backups to external storage. See [Backups and restore](./backups.md) |
| **Files** | A file browser over your instance's data |
| **Secrets** | Key-value secret storage other apps can request through the [secrets service](../creating_an_app/cross_app_services.md) |
| **OAuth provider** | Holds your Google and GitHub tokens so apps can act on your behalf. See the [oauth service spec](https://github.com/cloud-in-a-bottle/cloud-in-a-bottle/blob/main/services/oauth/README.md) |
| **Community chat** | A Matrix server and client, pre-configured to join the Cloud in a Bottle chat server |

Each one is an ordinary app on its own subdomain, and you can remove any of them.

## Installing apps

Install from the catalog, a repository, or an exported app definition file.

**From the catalog.** Open the catalog app, find something, click Install. It hands you to the Deploy app page with the repository and name already filled in. The catalog is a curated feed of known-good apps; open a PR in the [app-manifest](https://github.com/cloud-in-a-bottle/app-manifest) repo to request adding a new app.

**From a git repository.** Deploy app → paste the URL of any repo with a `cloudinabottle.toml` at its root. Private GitHub repos prompt for authorization the first time. The router clones the repo, reads the manifest, builds the container image, and starts the app at `https://<app>.<your-domain>/`. See [Creating an App](../creating_an_app/overview.md) for more on creating your own apps.

**From app definitions.** On the System page, load an exported schema v2 Sharing or Private YAML file, review its apps and platform API-key names, then deploy. Older files must be re-exported. Loading installs only apps whose names are not already present and whose sources are available. Existing apps are skipped, and nothing is removed. Published host ports are passed to the normal install operation, which retains its usual permission-approval behavior.

A Private file always includes platform API-key verifier records. Load adds these atomically before installing apps. Existing keys retain their names and absolute expiries; keys absent from the file remain valid, and repeated loading never extends an expiry. The original key strings continue to work on the destination until expiry; expired keys stay invalid. Different keys can share a name. If importing fails, app installation stops. Sharing files contain no API-key records.

Definition files do not contain app data, databases or local source trees. The Secrets app is an ordinary app; its stored values remain ordinary app data. Local and unavailable bundled sources are skipped. Remote refs are configured branches, tags or commits, not a guarantee of the exact deployed version. Use [Backups and restore](./backups.md) for restoring data.

### Before you click install

The install page shows what the app asked for in its manifest: how much memory, which data it wants, whether it wants other apps' data, extra Linux capabilities, host devices, host networking, and which cross-app services it consumes. You should review this carefully. By default, apps have minimal permissions to do unsafe things in your space. But if given elevated access, the potential harm can become much greater. [Security](../how_it_works/security.md) explains what each request actually grants.

Updates get the same treatment: when an app's manifest changes, the update page shows the changed settings and any new service permissions, and nothing is granted until you approve.

### Updating apps

There's a button in the app details page to manually fetch + install any updates. The page also says when a newer version is available (a newer release for an app that follows releases, else a newer commit on the branch it tracks) and whether it would install as a prebuilt image or be built. It lists the upstream's refs without fetching anything, and asks the registry whether the target's prebuilt image is there. Apps can also update themselves: with "Also update apps" turned on in Settings, the daily update window first updates each running app to its latest version (its newest release, for an app that follows releases), one at a time, exactly as the button does. An update that adds permissions or changes an app's settings is left for the owner to approve on the app's page, and Settings lists those apps, and any whose update failed, after each run. Stopped apps, apps with local changes, and apps pinned to a commit are skipped. An app with nothing newer upstream, by the same check, is left as it is without pulling its repo.

## Who can use your apps

By default, only you. Every route of every app requires your owner session, and the router enforces that before the request reaches the app.

An app can open specific routes to everyone by listing them in `public_paths` in its manifest, which is how a blog, a webhook receiver, or a public share link works. That is all-or-nothing: a public path is public to the entire internet, and anything behind it is the app's job to protect.

There is no way yet to give a named person their own login to your instance or to specific apps; this is on the roadmap.

## Settings worth knowing about

- **Domains.** Add or remove the names the instance answers on. A public domain gets a wildcard certificate automatically, so every app is reachable over HTTPS without further work. See [Routing](../how_it_works/routing.md).
- **Archive storage.** Point the bulk-content tier at an S3 bucket instead of local disk. See [Data](../how_it_works/data.md#the-archive-tier).
- **API tokens.** Create and revoke the tokens the [CLI](./cli.md) and any scripts use. They are owner-equivalent, so give them expiries.
- **Owner account.** Change the username apps see, and your password.
- **Updates.** Check for and apply new Cloud in a Bottle versions. It pulls the code, runs any host migrations, and restarts, streaming progress while it goes. The remote decides what you update to: a plain URL follows tagged releases, `url#branch` follows a branch, and `url@tag-or-commit` pins a fixed version. When tracking a plain URL (and thus getting tagged releases), the instance can auto-update every day at a time you pick. You pick the timezone too (it starts as UTC), and the update keeps that local time when daylight saving time starts or ends. Apps can update at the same time (see above). On that channel you can also opt in to release candidates (tags like `v1.2.0-rc.1`), which arrive before the stable release but may be broken. An update briefly makes the dashboard and apps unavailable.

### Trying release candidates

On the tags channel, **Receive release-candidate updates (unstable)** changes which versions manual and scheduled updates install; checking it does not immediately start an update. Updates apply any newer stable releases first, then jump directly to the newest candidate. Turning the option off while on a candidate keeps that version installed until a newer stable release is available.

Older versions without this option ignore candidate tags. To try a candidate from one of those versions, set the remote to `url@vX.Y.Z-rc.N` and use **Save & update**. If the older Settings page has a separate **Save remote** button, save the remote and then choose **Update & restart**. Once the candidate is installed, return the remote to the plain URL and enable release-candidate updates to receive subsequent candidates automatically.

## Backups

See [backups](./backups.md).
