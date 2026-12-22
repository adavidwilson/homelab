# Guest workloads and services

The host stays minimal: Incus, KVM, networking/NAT, firewall, Tailscale,
storage, transactional updates. Workloads run as unprivileged Incus guests on
the OpenTofu-managed `homelab0` bridge (`10.10.0.1/24`, NAT).

## Current guest catalog

The source of truth is `config/homelab.yaml`; `scripts/render_config.py`
derives OpenTofu variables, the Ansible inventory, per-guest firewall rules and
Caddy route definitions from it.

| Guest | Address | Type | Resources | Role |
|---|---|---|---|---|
| `mgmt` | `10.10.0.2` | LXC container | 2 CPU / 2 GiB / 12 GiB | Operator-bootstrapped management guest: OpenTofu, Ansible, Git and reconciliation timer. |
| `update-server` | `10.10.0.3` | LXC container | 1 CPU / 512 MiB / 8 GiB | Serves the signed IncusOS update mirror over HTTP on port 8080 (full mirror ~2.2 GiB). |
| `caddy` | `10.10.0.10` | LXC container | 1 CPU / 512 MiB / 4 GiB | HTTPS ingress for `*.lab.<domain>` using the deSEC DNS-01 module. |
| `dns` | `10.10.0.53` | LXC container | 1 CPU / 256 MiB / 2 GiB | Private tailnet split-DNS resolver for `*.lab.<domain>` (no public A records). |
| `hermes` | `10.10.0.40` | VM | 4 CPU / 5 GiB / 60 GiB | Hermes Agent with SSH and a graphical VNC session; the only VM. |
| `test-app` | `10.10.0.60` | LXC container | 1 CPU / 256 MiB / 3 GiB | Example backend used to verify Caddy proxying and firewall isolation. |

Incus containers are unprivileged by default. The `homelab` profile explicitly
sets `security.nesting=false`; no guest uses `security.privileged` or nesting.

## Caddy runtime

Caddy is an unprivileged LXC container running the pinned custom Caddy native
binary as a systemd system service (`/usr/local/bin/caddy`, user `caddy`,
`CAP_NET_BIND_SERVICE` for ports 80 and 443). Debian's packaged Caddy does not include
the `caddy-dns/desec` module required for DNS-01, so the builder uses rootless
Podman/`xcaddy` (`applications/caddy/Containerfile`) to compile the binary and
exports it as `out/artifacts/caddy` (`sha256` + version metadata). The bootstrap
copies that binary into the `caddy` guest; there is no Podman or OCI runtime
inside the guest.

Hermes is the only VM: it carries a desktop/VNC session and the Hermes Agent
installation, which is cleaner to isolate with its own kernel and disk. Its
Ansible role installs no Podman stack.

## Networking model for guests

```text
guest eth0 -> homelab0 (10.10.0.1/24, NAT by OpenTofu/Incus) -> host routing ->
wlan0 -> Wi-Fi AP
```

* `homelab0` is created by the operator bootstrap through OpenTofu with
  `ipv4.address=10.10.0.1/24`, `ipv4.nat=true`, `ipv6.address=none`.
* Guests receive static IPv4 addresses from the catalog (`10.10.0.2`,
  `10.10.0.3`, `10.10.0.10`, etc.).
* Tailnet access to guests arrives through the host's advertised
  `10.10.0.0/24` Tailscale route (approve it in the tailnet admin console).
  The host is the only Tailscale node; guests do not need Tailscale. Tailscale
  subnet-router SNAT is on by default, so guests see source `10.10.0.1`; the
  guest firewalls allow both `10.10.0.1` and `100.64.0.0/10`.
* Each guest gets an `nftables` input firewall generated from the catalog:
  * Caddy accepts TCP 80 and 443 from the tailnet (`100.64.0.0/10`) and host
    SNAT (`10.10.0.1/32`); port 80 only answers with a permanent redirect to
    `https://` and never serves application content.
  * The DNS guest accepts UDP/TCP 53 from the tailnet, host SNAT, and the
    management guest; it answers only the private `lab.<domain>` zone.
  * The update server accepts TCP 8080 from the host (`10.10.0.1`) and the
    management guest (`10.10.0.2`).
  * The test backend accepts TCP 8080 from Caddy only (`10.10.0.10`).
  * Hermes accepts SSH from the management guest and SSH/VNC from the tailnet,
    plus HTTP 9120 from Caddy.
  * The management guest has default-deny ingress; operator and Ansible access
    it through the host Incus API, and it reaches the host API directly over
    `homelab0` at `https://10.10.0.1:8443`.
* Host firewall: TCP 8443 is dropped on every interface except loopback,
  `_tailscale0`, and the management guest exception on `homelab0`
  (`10.10.0.2`). Guest-to-guest traffic is not routed by the guest firewall;
  Caddy is the only intended ingress path to backend services.

The host's default `incusbr0` remains available for Incus's own defaults and
testing, but service guests are intentionally placed on `homelab0`.

## Caddy and deSEC

* Caddy runs as the system `caddy` user (home/data `/var/lib/caddy`, mode
  `0700`) with `/etc/caddy/Caddyfile` (root:`caddy`, mode `0640`).
* The binary is built from `applications/caddy/Containerfile` with pinned Caddy
  `2.11.9` and `github.com/caddy-dns/desec@v1.1.1`; `scripts/build_caddy.sh`
  exports `out/artifacts/caddy`, `caddy.sha256` and `caddy.version` for the
  bootstrap to stage and checksum-verify.
* `Caddyfile.j2` renders an explicit `http://LAB_DOMAIN, http://*.LAB_DOMAIN`
  site that permanently redirects to `https://{host}{uri}`, plus a wildcard
  HTTPS route for `LAB_DOMAIN` and one host route per entry in `http_services`;
  static responses and reverse proxies are configured from the catalog.
* The deSEC token is stored mode `0600` root-owned in
  `/etc/caddy/desec.env` on the Caddy guest and mode `0600` on the management
  guest (`/srv/homelab/secrets/desec-token`). It is never committed or baked
  into images. The systemd unit loads the environment file (`EnvironmentFile=`).
* ACME defaults to Let's Encrypt staging (`CADDY_ACME_MODE=staging` in
  `site.env`); switch to `production` deliberately after DNS and ingress work.
* Caddy's DNS-01 propagation checks use `tls_resolvers 1.1.1.1 9.9.9.9` in the
  global options rather than the guest's systemd-resolved stub. In the QEMU
  test the stub's upstream Incus bridge resolver timed out on
  `_acme-challenge` CNAME/TXT lookups; public resolvers see only the public
  `_acme-challenge` records (the lab service names are not published in DNS).

## Private tailnet DNS

The public deSEC zone for `lab.<domain>` contains only delegation NS records
and the `_acme-challenge` TXT records used by Caddy's DNS-01 client. Service
names are deliberately **not** published in public DNS. Instead the `dns`
guest (`10.10.0.53`) runs dnsmasq as an authoritative resolver that answers
`*.lab.<domain>` with the Caddy guest address (`10.10.0.10`) and refuses other
queries (`local=/<domain>/`, no recursion). Extra private-zone A records for
non-HTTP endpoints come from `dns_records` in `config/homelab.yaml`:
`hermes-ssh.lab.<domain>` and `hermes-vnc.lab.<domain>` answer `10.10.0.40`
(the Hermes VM) so SSH and VNC use the same DNS zone as the web services.

In the Tailscale admin console (DNS page), add a custom nameserver
`10.10.0.53` with **Restrict to search domain** set to `lab.<domain>` (split
DNS). Tailnet clients that accept the advertised `10.10.0.0/24` subnet route
then resolve `caddy.lab.<domain>`, `test.lab.<domain>`, etc. over the tailnet,
reach Caddy on `10.10.0.10:443`, and validate its wildcard Let's Encrypt
certificate. The resolver is not reachable from the LAN (Wi-Fi rules drop all
but WireGuard) and Caddy's guest firewall only accepts tailnet source
addresses.

## Hermes

* Hermes is a `type: virtual-machine` guest with a cloud-init root SSH key
  generated per install by `scripts/bootstrap.sh` and stored on the management
  guest at `/root/.ssh/homelab_hermes_ed25519`.
* The role installs the Debian packages (TigerVNC/openbox desktop plus AT-SPI
  and Chromium/cua-driver runtime libraries), creates the `hermes` user, runs
  the pinned Hermes Agent installer with the full feature set — packaged
  Chromium (Playwright Chrome for Testing) for `browser_exec` / headed browser
  and `cua-driver` for `computer_use` — and enables SSH plus a
  TigerVNC/openbox user session on display `:1`/port 5900.
* The VNC session runs on the user's systemd D-Bus (so desktop apps and the
  gateway share one AT-SPI accessibility bus); the `hermes-gateway.service`
  user unit gets a drop-in exporting `DISPLAY=:1` and
  `XAUTHORITY=/home/hermes/.Xauthority`, and `~/.bashrc` exports `DISPLAY=:1`
  for interactive SSH sessions. VNC and SSH are reachable only from the
  tailnet through the generated guest firewall rules.
* The Hermes webapp is enabled (0.0.0.0:9120, public URL
  `https://hermes.<lab_domain>`, Caddy's IP in `dashboard.trusted_proxies`,
  `plugins.load_timeout_seconds 45`); a random basic-auth sign-in password is
  generated once and stored at `/home/hermes/.hermes/webapp-password.txt`
  (0600, user `hermes`). Retrieve it over SSH (`root` or `hermes` with the
  operator key). Tailnet clients reach the webapp at
  `https://hermes.<lab_domain>`, SSH at `hermes-ssh.<lab_domain>` (root and
  `hermes` user accept `out/bootstrap/hermes_ed25519`), and VNC at
  `hermes-vnc.<lab_domain>:5900`.
* Back up the VM disk with Incus export/snapshots or a guest-level backup tool;
  host A/B rollback does not include guest disks.

## Future services

Additional services should be added as unprivileged LXC containers in
`config/homelab.yaml` with their own Ansible role, least-privilege `nftables`
rules and Caddy route. Use a VM only when a service needs its own kernel or a
desktop session that cannot reasonably live in a container. Prefer native
packages inside the unprivileged container over nested container runtimes
unless a custom image is required (as with Caddy's deSEC module).
