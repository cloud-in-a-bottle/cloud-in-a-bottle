# Keeping a server private

A Bottle instance is built to live on the public internet, but you don't have to put it there. Maybe you're trying it out, it holds things only you should see, or you don't have a domain yet. [Tailscale](https://tailscale.com) makes the instance reachable only from devices on your tailnet, wherever those devices are connected to the internet, without opening any ports on your router.

The trade-off is that anyone you want to share an app with needs to be on your tailnet too, and app features that rely on the outside world reaching in (webhooks, federation, email) won't work.

These steps assume you have already provisioned an instance and can access its dashboard. They work the same whether the instance is a VM on a [shared machine](./shared_homeserver.md) or [Mac](./mac_homeserver.md), a [dedicated home server](./dedicated_homeserver.md), or a [cloud instance](./cloud_instance.md). Don't combine them with [taking the instance public](./home_network.md): option B below repurposes the `public_ip` setting.

On a machine with its own public IP (most cloud instances), also block ports 80 and 443 from the internet in your provider's firewall: Caddy listens on all interfaces, so the instance would otherwise still answer anyone who reaches that IP.

Run the commands in this guide from the terminal in the Cloud in a Bottle dashboard or over SSH to the instance.

## 1. Lock down your tailnet

By default, every device on a tailnet can connect to every other one. Before the instance joins, give it a [tag](https://tailscale.com/kb/1068/tags) and write access rules so your devices can reach it but it can't reach them. A tagged machine has no user identity, so as long as no rule has the tag as its *source*, it can't initiate connections to anything. That rule is enforced by the receiving device, so even a compromised instance can't get around it.

In the Tailscale admin console, open **Access controls** and use the visual editor:

- **Tags:** create `tag:bottle`, owned by `autogroup:admin` (or `autogroup:member` on a personal tailnet).
- **General access rules:** replace the default allow-all rule with:
  - your devices → your devices (`autogroup:member` → `autogroup:self`): all ports
  - your devices → the instance (`autogroup:member` → `tag:bottle`): `tcp:80`, `tcp:443`, `tcp:53`, `udp:53`, and `tcp:22` if you want SSH over the tailnet

Do this first. Joining with a tag your policy doesn't define fails with `requested tags [tag:bottle] are invalid or not permitted`.

## 2. Install and connect Tailscale

Install Tailscale on the instance from Tailscale's apt repository. (The snap works too, but its service is named `snap.tailscale.tailscaled`; option B below orders the instance after `tailscaled.service`.)

```bash
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list | sudo tee /etc/apt/sources.list.d/tailscale.list
sudo apt-get update && sudo apt-get install -y tailscale
```

Then log in to Tailscale with the tag:

```bash
sudo tailscale up --hostname=bottle --advertise-tags=tag:bottle --accept-dns=false
tailscale ip -4
```

Open the URL it prints to approve the machine. Alternatively, generate a tagged, single-use auth key in the admin console and pass it with `--auth-key=...`. `--accept-dns=false` keeps the instance on its own resolver. `tailscale ip -4` prints the instance's tailnet address, `<tailscale-ip>` below.

Tagged machines don't have key expiry enabled. If you tag an already-joined machine from the admin console instead, disable key expiry for it there, or it will drop off the tailnet when its key expires.

## 3. Turn on Caddy

Domains are served on ports 80 and 443 by Caddy, which the instance starts only if `start_caddy` is set. The VM image ships with it off. Edit `/home/host/.openhost/local_compute_space/config.toml` and set, under `[openhost]`:

```toml
start_caddy = true
```

Then restart with `sudo systemctl restart openhost`. Without this the instance only answers on `:8080`, and a domain name can't include a port.

## 4. Give it a name

Cloud in a Bottle routes to apps by subdomain, so the instance needs a name with a working wildcard: `foo.<name>` has to resolve too. Tailscale's MagicDNS can't do that; it gives each machine exactly one name. Pick one of the options below.

### Option A: a domain you own (HTTP or HTTPS)

Choose a domain you control the DNS for. We'll use `bottle.example.com`. Create these records at your DNS provider using the address `tailscale ip -4` printed:

| Type | Name                   | Value                |
|------|------------------------|----------------------|
| `A`  | `bottle.example.com`   | `<tailscale-ip>`     |
| `A`  | `*.bottle.example.com` | `<tailscale-ip>`     |

The wildcard record gives every app its own working subdomain. These records are public, but the address is only reachable from your tailnet.

Using your existing connection to the dashboard, open **Settings → Domains** and enter `bottle.example.com`. Choose **HTTP** to continue serving plain HTTP, or **HTTPS** to serve the domain with a certificate.

#### HTTP

Choose **HTTP** and click **Add domain**.

#### HTTPS

Choose **HTTPS** and click **Add domain**. The initial automatic certificate attempt may fail because this setup keeps DNS at your provider rather than delegating it to the instance. Use [acme.sh](https://github.com/acmesh-official/acme.sh) with your DNS provider's [DNS API plugin](https://github.com/acmesh-official/acme.sh/wiki/dnsapi) to complete the DNS-01 challenge and issue a wildcard certificate:

```bash
DOMAIN=bottle.example.com
CERT_DIR=/home/host/.openhost/local_compute_space/persistent_data/openhost/certs
sudo install -d -o host -g host "$CERT_DIR"
curl -fsSL https://get.acme.sh | sh -s email=you@example.com
# Export the credentials required by your DNS provider's plugin first.
~/.acme.sh/acme.sh --issue --server letsencrypt --dns dns_yourprovider \
  -d "$DOMAIN" -d "*.$DOMAIN"
~/.acme.sh/acme.sh --install-cert -d "$DOMAIN" \
  --fullchain-file "$CERT_DIR/$DOMAIN.pem" \
  --key-file "$CERT_DIR/$DOMAIN.key" \
  --reloadcmd "sudo systemctl restart openhost"
sudo chown host:host "$CERT_DIR/$DOMAIN.pem" "$CERT_DIR/$DOMAIN.key"
sudo chmod 0644 "$CERT_DIR/$DOMAIN.pem"
sudo chmod 0600 "$CERT_DIR/$DOMAIN.key"
```

The dashboard is then reachable at `https://bottle.example.com`, apps at `https://<app>.bottle.example.com`, and acme.sh renews and installs the certificate through the same DNS API.

### Option B: no domain (HTTP only)

Without a domain, the instance can answer DNS for a private name itself, and Tailscale's [split DNS](https://tailscale.com/kb/1054/dns) sends lookups for that name to it. We'll use `bottle.internal`; `.internal` is reserved for private networks, so it can't collide with a real site.

This repurposes `public_ip`, normally the server's public address, to hold its tailnet address. When the instance's CoreDNS is enabled, it publishes `@`, `ns`, and `*` records pointing at `public_ip` for every domain, and listens on that address if it exists on the machine. It's HTTP only, because no public CA issues certificates for `.internal` names. Tailscale's WireGuard tunnel encrypts the traffic anyway, but browsers will show "Not secure".

**1. Point CoreDNS at the tailnet address.** In `/home/host/.openhost/local_compute_space/config.toml`, under `[openhost]`:

```toml
coredns_enabled = true
public_ip = "<tailscale-ip>"
```

The VM image ships with `public_ip` set to a placeholder from the build machine, so make sure you replace it.

**2. Make the instance wait for Tailscale at boot.** CoreDNS listens on `public_ip` only if that address exists when the instance starts; otherwise it quietly falls back to another interface. The instance's service only waits for basic networking, so add an override that waits for the tailnet address:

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

If Tailscale never comes up, the instance still starts after 90 seconds, so the dashboard stays reachable the way it was before.

**3. Add the domain.** Using your existing connection to the dashboard, open **Settings → Domains**, enter `bottle.internal`, choose **HTTP**, and click **Add domain**. Then check that CoreDNS answers on the tailnet address, and only for its own zone:

```bash
dig +short @<tailscale-ip> bottle.internal        # <tailscale-ip>
dig +short @<tailscale-ip> foo.bottle.internal    # <tailscale-ip>
dig +short @<tailscale-ip> example.com            # nothing
```

**4. Turn on split DNS.** In the Tailscale admin console under **DNS → Nameservers**, choose **Add nameserver → Custom**, enter `<tailscale-ip>`, enable **Restrict to domain**, and enter `bottle.internal`. Devices need Tailscale's DNS turned on, which is the default (*Use Tailscale DNS* on macOS and iOS, `--accept-dns` on Linux).

The dashboard is then reachable at `http://bottle.internal` and apps at `http://<app>.bottle.internal` from any device on your tailnet.

## 5. Make it primary

Test the new domain from another device on your tailnet first. Once it works, choose **Make primary** beside it in **Settings → Domains**. The instance and running apps restart, and your browser moves to the new domain; you may need to sign in again. You can then remove the old local domain.

After the switch, app links point at the new domain, so they only work from devices on your tailnet.

## Protecting your other devices

The access rules above already stop the instance from reaching your devices. For devices that only ever connect *out* (most laptops and phones), you can add a second layer that doesn't depend on the policy: Tailscale's [Shields Up](https://tailscale.com/kb/1072/client-preferences) mode, labelled **Allow incoming connections** (turned off) in the macOS, Windows, iOS, and Android apps, or `sudo tailscale set --shields-up` on Linux. It blocks every incoming tailnet connection to that device, including from your other devices, so leave it off on machines you SSH into.

This only covers traffic over Tailscale. If the instance runs in a VM on your home network, the VM can usually still reach other devices on your LAN directly.
