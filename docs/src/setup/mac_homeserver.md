# Deploying on a Mac

Use this path when you want to run Cloud in a Bottle on a Mac you also use for other things: your laptop, a Mac mini on a shelf, etc.

Cloud in a Bottle wants to install directly on the host. It runs various system services, sets system-level configuration, and expects to be able to manage the system ongoing. So instead of installing on macOS, you give it its own Ubuntu VM to live inside. Everything it does stays inside the VM's disk image. This is the Mac-specific version of [Deploying on a shared home machine](./shared_homeserver.md); see that page for Linux hosts, VirtualBox, or libvirt.

This page is in three parts. Part 1 gets a working instance running inside a VM from our pre-built image. [Part 2](#part-2-private-access-over-tailscale) makes it reachable from your other devices over Tailscale, without buying a domain. [Part 3](#part-3-taking-it-public) points at the guides for putting it on the public internet.

## Part 1: download and run the VM image

Requirements:
- an Apple silicon Mac (M1 or later). The `-arm64.qcow2` image runs under Apple's Hypervisor.framework at near-native speed.
- [Homebrew](https://brew.sh), then:

```bash
brew install qemu socat
```

`qemu` is the hypervisor and ships the UEFI firmware the arm64 image boots with. `socat` is used below to talk to the VM's serial console and control socket.

If you'd rather click than script, [UTM](https://mac.getutm.app/) also works: create a new *Virtualize* VM of type *Linux*, import the `.qcow2` as an existing drive, and add port forwards for `8080` and `22`. The rest of this page assumes plain QEMU.

Grab the `-arm64.qcow2` for the latest version from the [releases page](https://github.com/cloud-in-a-bottle/cloud-in-a-bottle/releases).

### Prepare the disk

Keep everything for the VM in one directory, and work on a copy of the download so you can always start over:

```bash
mkdir -p ~/cloud-in-a-bottle && cd ~/cloud-in-a-bottle
cp ~/Downloads/cloud-in-a-bottle-<version>-arm64.qcow2 disk.qcow2
qemu-img resize disk.qcow2 200G
```

The image ships at 20 GB (the minimum). Resize it to whatever you want your instance to have; the root filesystem grows to fill it on first boot. qcow2 files are sparse, so a 200 GB disk only takes as much space on your Mac as the VM has actually written. Resize *before* the first boot.

### Boot it

Save this as `~/cloud-in-a-bottle/start.sh` and `chmod +x` it:

```bash
#!/bin/zsh
cd "$(dirname "$0")"
exec caffeinate -i qemu-system-aarch64 -accel hvf -machine virt -cpu host -smp 4 -m 8192 \
  -bios "$(brew --prefix)/share/qemu/edk2-aarch64-code.fd" \
  -drive file=disk.qcow2,format=qcow2,if=virtio,discard=unmap \
  -netdev user,id=n0,hostfwd=tcp:127.0.0.1:8080-:8080,hostfwd=tcp:127.0.0.1:2222-:22 \
  -device virtio-net-pci,netdev=n0 \
  -display none -serial unix:console.sock,server,nowait \
  -monitor none -qmp unix:qmp.sock,server,nowait \
  -pidfile vm.pid
```

What the Mac-specific parts do:
- `-accel hvf` uses Apple's hypervisor (the Mac equivalent of `-enable-kvm`).
- `-bios` points at the edk2 UEFI firmware Homebrew's `qemu` installs; the arm64 image won't boot without it.
- `caffeinate -i` stops the Mac from idle-sleeping while the VM runs. A sleeping Mac pauses the VM. See [Keeping it awake](#keeping-it-awake) for closing the lid.
- `hostfwd=tcp:127.0.0.1:...` forwards the guest's `:8080` and `:22` to `:8080` and `:2222` on your Mac, on **localhost only**. Leave off the `127.0.0.1` and they're reachable from your whole LAN, which with the macOS firewall off (the default) means anyone on your Wi-Fi can reach the login page and the VM's SSH.
- `-display none -serial unix:console.sock` runs headless with the serial console on a socket you can attach to later, instead of tying up a terminal.
- `-qmp unix:qmp.sock` is a control socket, used below for clean shutdowns.
- `-smp`/`-m` set vCPUs and RAM. Give it at least 1 vCPU and 2 GB. macOS only hands the VM memory as the guest touches it, so `-m 8192` doesn't take 8 GB up front. It does creep up over time as Linux fills spare RAM with page cache, and isn't returned until the VM restarts.

Start it in the background, detached from your terminal so it survives closing the window:

```bash
cd ~/cloud-in-a-bottle && nohup ./start.sh > qemu.log 2>&1 &
```

First boot runs `bottle-prepare.service` before the dashboard comes up; give it a minute.

### Console, shutdown, and SSH

Save these next to `start.sh`:

`console.sh` attaches to the serial console. Press Enter for a login prompt and Ctrl-C to detach; the VM keeps running.

```bash
#!/bin/zsh
exec socat -,raw,echo=0,escape=0x03 UNIX-CONNECT:"$(dirname "$0")/console.sock"
```

`stop.sh` asks the guest to shut down cleanly, like pressing the power button, and waits for it:

```bash
#!/bin/zsh
cd "$(dirname "$0")"
printf '{"execute":"qmp_capabilities"}\n{"execute":"system_powerdown"}\n' | socat - UNIX-CONNECT:qmp.sock >/dev/null
while [ -f vm.pid ] && kill -0 $(cat vm.pid) 2>/dev/null; do sleep 1; done; echo "VM stopped"
```

The console logs in as user `host` with password `cloudinabottle`. **Change it right away** with `passwd`. `host` has passwordless `sudo`. To get SSH access, append your public key while logged in on the console:

```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
echo "ssh-ed25519 AAAAC3Nz... you@yourmac" >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

Use the contents of `~/.ssh/id_ed25519.pub` on your Mac, not the placeholder above. If you don't have one yet, run `ssh-keygen -t ed25519` first. Then connect with `ssh -p 2222 host@localhost`. Once that works you can turn off password logins entirely:

```bash
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n' | sudo tee /etc/ssh/sshd_config.d/10-keys-only.conf
sudo systemctl restart ssh
```

### Keeping it awake

The VM only runs while the Mac is awake. `caffeinate -i` in `start.sh` covers idle sleep, but **closing the lid always sleeps the Mac**, and `caffeinate` can't stop that. Options:

- **Clamshell mode:** with power *and* an external display connected, a closed lid doesn't sleep the Mac. This is Apple's supported way.
- **[Amphetamine](https://apps.apple.com/app/amphetamine/id937984704)** (free, Mac App Store) has a closed-display mode that can be limited to when the charger is connected.
- **`sudo pmset -a disablesleep 1`** disables sleep entirely, including lid close, until you run `sudo pmset -a disablesleep 0`. It applies on battery too, so don't put the Mac in a bag with this on: it'll run hot and drain flat.

Keep it plugged in either way. The VM also doesn't start on its own after a reboot; run `start.sh` again (or set up a launchd job).

### Access it

Point a browser at `http://lvh.me:8080/`. Create your owner account and you're good to go!

`http://localhost:8080/` also works until the owner account exists. After that the dashboard only answers on its configured domains and `localhost` gets a 404, so use `lvh.me`. The browser may show an empty response right after setup while the instance restarts into the full dashboard; reload after a second.

### Reaching your apps

Cloud in a Bottle routes to apps by subdomain: an app named `foo` lives at `foo.<domain>`. The appliance has no real domain, so it uses [`lvh.me`](https://lvh.me), a public convenience domain where both `lvh.me` and `*.lvh.me` resolve to `127.0.0.1`.

On the Mac running the VM, the dashboard is at `http://lvh.me:8080/` and an app named `foo` at `http://foo.lvh.me:8080/`.

`lvh.me` resolves to the `127.0.0.1` of whatever device is browsing, and the forwards above are localhost-only, so other devices can't use these addresses. To reach the instance from your phone or another computer, set up [Part 2](#part-2-private-access-over-tailscale).

### What the VM can reach

QEMU's built-in (`user`) networking makes the VM's outbound connections from the QEMU process on your Mac. So the guest can reach anything your Mac can: other devices on your LAN, and services on your Mac that only listen on `127.0.0.1`, which the guest sees at `10.0.2.2`. Keep that in mind before running apps you don't trust. Fencing it in takes running QEMU as a dedicated macOS user plus `pf` rules blocking that user from private address ranges; that's outside the scope of this page.

## Part 2: private access over Tailscale

This makes the instance reachable from your own devices, wherever they are, at `http://bottle.internal` and `http://<app>.bottle.internal`. Nothing is exposed to the public internet and you don't need to own a domain.

Tailscale's MagicDNS gives each machine exactly one name and can't serve wildcard subdomains, so it can't route apps on its own. Instead, the instance's built-in CoreDNS answers for a private zone, and Tailscale's split DNS sends lookups for that zone to it.

> This repurposes `public_ip`, which is normally the server's public address, to hold its Tailscale address. It works because the instance publishes `@`, `ns`, and `*` A records pointing at `public_ip` for each domain, and binds CoreDNS to that address when it exists on the machine. It's HTTP only: no public CA issues certificates for `.internal` names. Tailscale's WireGuard tunnel encrypts the traffic anyway, but browsers will show "Not secure".

### 1. Define a tag for the VM

Tag the VM so it has no user identity on your tailnet: with no access rule that has the tag as a *source*, it can't initiate connections to any of your devices. In the Tailscale admin console, open **Access controls** and use the visual editor:

- **Tags:** create `tag:bottle` owned by `autogroup:admin` (or `autogroup:member` on a personal tailnet).
- **General access rules:** replace the default allow-all with
  - your devices → your devices (`autogroup:member` → `autogroup:self`), all ports
  - your devices → `tag:bottle` (`autogroup:member` → `tag:bottle`), on `tcp:80`, `tcp:53`, `udp:53`, and `tcp:22`

Do this first; joining with a tag your policy doesn't define fails with `requested tags [tag:bottle] are invalid or not permitted`.

### 2. Install Tailscale in the VM

Over SSH into the VM (`ssh -p 2222 host@localhost`). The apt package, rather than the snap, gives a plain `tailscaled.service` to order the instance after:

```bash
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list | sudo tee /etc/apt/sources.list.d/tailscale.list
sudo apt-get update && sudo apt-get install -y tailscale
sudo tailscale up --hostname=bottle --advertise-tags=tag:bottle --accept-dns=false
tailscale ip -4
```

Open the printed URL to approve it. Note the `100.x.y.z` address from `tailscale ip -4`; it's `<ts-ip>` below. (Alternatively, generate a tagged, single-use auth key in the admin console and pass `--auth-key=...`.) Tagged machines don't have key expiry enabled. If you tag an existing machine in the console instead, disable its key expiry there.

### 3. Point the instance at its Tailscale address

Edit `/home/host/.openhost/local_compute_space/config.toml` and set, under `[openhost]`:

```toml
coredns_enabled = true
public_ip = "<ts-ip>"
start_caddy = true
```

The image ships with `public_ip` set to a placeholder from the build machine, so make sure you replace it. `start_caddy` serves plain-HTTP domains on port 80; domain names can't carry a port, so without it you'd be stuck on `:8080` with no way to say so.

CoreDNS binds to `public_ip` only if that address exists when the instance starts, and otherwise quietly falls back to another interface. Make the instance wait for Tailscale:

```bash
sudo mkdir -p /etc/systemd/system/openhost.service.d
sudo tee /etc/systemd/system/openhost.service.d/10-tailscale.conf >/dev/null <<'EOF'
[Unit]
After=tailscaled.service
Wants=tailscaled.service

[Service]
ExecStartPre=/bin/sh -c "for i in $(seq 90); do ip -4 -o addr show dev tailscale0 2>/dev/null | grep -q inet && exit 0; sleep 1; done; echo 'tailscale0 has no IPv4 after 90s' >&2; exit 0"
EOF
sudo systemctl daemon-reload && sudo systemctl restart openhost
```

### 4. Add the domain

In the dashboard (`http://lvh.me:8080/`), go to **Settings → Domains**, enter `bottle.internal`, choose plain HTTP (not *Public (HTTPS)*), and click **Add domain**. `.internal` is reserved for private networks, so it can't collide with a real site.

Check from inside the VM that CoreDNS is now answering on the Tailscale address, and only for its own zone:

```bash
dig +short @<ts-ip> bottle.internal        # <ts-ip>
dig +short @<ts-ip> foo.bottle.internal    # <ts-ip>
dig +short @<ts-ip> example.com            # nothing
```

### 5. Turn on split DNS

In the Tailscale admin console under **DNS → Nameservers**, add a custom nameserver `<ts-ip>`, enable **Restrict to domain**, and enter `bottle.internal`. Clients need Tailscale DNS on (*Use Tailscale DNS* on macOS/iOS, the default).

From another device on your tailnet, `http://bottle.internal/` should show the login page. Once it does, click **Make primary** next to `bottle.internal` in **Settings → Domains** so app links use it. Don't make it primary before testing from a tailnet device: afterwards, app links only work on devices running Tailscale.

For devices that only ever reach *out* (laptops, phones), you can also turn on Tailscale's **Shields Up** ("Allow incoming connections" off). That blocks all incoming tailnet connections on that device regardless of the policy.

## Part 3: taking it public

To put the instance on the public internet instead, follow [Exposing a home server](./home_network.md). The Cloudflare Tunnel option there runs entirely inside the VM and works the same on a Mac. A Mac at home generally won't have a static IP, so [Exposing a server with a static IP](./static_ip.md) doesn't apply.
