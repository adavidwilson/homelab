# Guest workloads and services

The host stays minimal: Incus, KVM, networking/NAT, firewall, Tailscale,
storage, transactional updates. Workloads run as Incus guests on the host's
`incusbr0` NAT bridge (created by `incus.yaml` `apply_defaults: true`).

## Networking model for guests

```
guest eth0 -> incusbr0 (10.x.x.0/24, Incus DHCP+DNS, NAT) -> host routing ->
wlan0 -> Wi-Fi AP
```

* Guests receive DHCP/DNS from Incus's bridge dnsmasq; outbound IPv4 is
  masqueraded by Incus's nftables rules through the host's Wi-Fi default route.
* Static DHCP leases/IP reservations are configured via Incus:
  `incus network set incusbr0 ipv4.dhcp.ranges ...` and per-instance
  `ipv4.address` (or `ipv4.dhcp.gateway`/static allocation via
  `security.ipv4_filtering` etc. if needed).
* Guest-to-guest traffic on `incusbr0` is allowed by default; isolation can be
  added later using Incus network ACLs (`incus network acl`) on the bridge.
* Guest access from the tailnet: host advertises `10.10.0.0/24` via Tailscale
  (`services.yaml`). Approve the subnet route in the tailnet admin console;
  then tailnet clients can reach guest `10.x` addresses via the host. If only
  per-service tailnet exposure is wanted, run Tailscale inside each guest
  (e.g. Hermes VM) instead of advertising the guest subnet.
* Management of the host API is tailnet-only (nftables drop on 8443 except
  lo/tailscale0). Guest SSH/VNC should listen only on `incusbr0` or tailscale
  inside the guest, not on the public internet; the host has no port forwards
  to guests.

## MVP: Hermes Agent VM

Intended definition (to be applied with `incus` over the tailnet using the
admin client certificate; provisioning script is future work — the commands
below are the verified upstream Incus interface):

```bash
# On the admin machine (tailnet), using keys/admin-client.crt/key:
INCUS_CONF_DIR=~/.config/incus
incus remote add atlas https://<host-tailscale-ip>:8443 --auth-type tls \
    --accept-certificate --token="" # or configure client.crt/key in remote dir
incus launch images:debian/13 hermes --vm \
    -c limits.cpu=4 -c limits.memory=6GiB \
    -c security.secureboot=false \
    -d root,size=60GiB
```

* Dedicated VM (not a system container) per requirements: independent guest
  OS, SSH administration, graphical access via VNC, resource limits,
  persistent disk, backup/recovery independent of host A/B rollback, and no
  unnecessary host privileges.
* Inside the VM: Debian 13, openssh-server, a VNC server (e.g. x11vnc/TigerVNC)
  bound to the Incus bridge/tailnet only, Podman optional for app containers,
  Hermes Agent installed in its own environment.
* Access: SSH and VNC via the guest's address over the tailnet (either the
  advertised `10.x` route or Install Tailscale inside the VM and restrict
  credentials to tailscale0). Do not expose VNC to the LAN.
* Backups: `incus export`/snapshot the VM (own volume) to the NAS/Borg target;
  host rollback does not include guest data.

**Status:** the VM has not been created automatically by this project yet
(no guest provisioning script exists); the QEMU E2E tests prove that an Incus
container can be launched, get DHCP/DNS, and reach the Internet through the
NAT bridge, but Hermes VM provisioning/backup remains manual/future work.

## Caddy + deSEC DNS-01 (`*.lab.<domain>`)

Design (not yet deployed in this iteration):

* Caddy runs as an **Incus guest** (system container or small VM), not on the
  host. Build Caddy with the deSEC DNS provider module:
  `xcaddy build --with github.com/caddy-dns/desec`.
* Domain: configurable `LAB_DOMAIN` (example `lab.example.com`); delegated
  zone (e.g. `lab.<yourdomain>`) hosted at deSEC with DNSSEC. Replace example
  values; do not hard-code a real domain in project files.
* DNS-01 challenge for all `*.lab.<domain>` hostnames via deSEC API; the
  deSEC token should be scoped as narrowly as deSEC allows (token limited to
  the delegated zone / TXT challenges; do not use an account-wide token).
* Token handling: store in `secrets/desec-token` locally and inject into the
  Caddy guest at provisioning time (e.g. via Incus `file push` or cloud-init
  config), never into the host seed/ISO or Git. Caddy config references an
  environment variable/file with mode 600 inside the guest.
* Tailnet-only exposure: either run Tailscale inside the Caddy guest and bind
  Caddy to its tailscale interface, or bind to `incusbr0` and rely on the host's
  advertised subnet route + tailnet ACLs to restrict access (no port forwards).
  Prefer Tailscale split DNS or public DNS A records pointing to the tailnet
  IP only? Public DNS records pointing at `100.x` Tailscale addresses are
  possible (split-horizon not needed for tailnet clients); alternatively use
  tailnet split DNS for `*.lab.<domain>` to route to the Caddy guest's
  tailnet IP. Choose during deployment; do not expose Caddy publicly just for
  ACME — DNS-01 removes that need.
* Certificate issuance works without opening inbound HTTP/HTTPS: Caddy performs
  DNS-01 via deSEC API.

**Status:** documented design only; Caddy guest, deSEC token injection and
DNS records were not implemented/tested in this iteration. `secrets/desec-token`
exists in the local secrets store but is not read by any build script and is
never embedded in images/seeds.

## Future services

Anticipated: AdGuard Home, Gitea, Jellyfin, Borg backup, etc.

* Prefer Incus system containers for simple services; use VMs where stronger
  isolation or a separate kernel/application-container environment is needed
  (Podman quadlets inside a dedicated "services" guest is a good pattern; do
  not create a VM per service automatically).
* AdGuard Home could be run in a container and set as DHCP DNS for guests
  (and optionally for the host via `network.yaml` `dns.nameservers` pointing at
  the guest IP after it exists; careful bootstrap ordering).
* Quick Sync for Jellyfin needs the i915 GPU firmware consideration in
  `docs/hardware.md` and `/dev/dri` passthrough through Incus.
* Backup: Borg/restic target on the NAS; guest-level backups.

## Preseed and profiles

`incus.yaml` currently enables `apply_defaults` (storage pool `local`,
network `incusbr0`, default profile `eth0` on `incusbr0`, root disk on `local`)
and trusts the admin client certificate. Additional projects/profiles (e.g. a
`services` project with resource limits) can be added to the preseed or via the
API after first boot; they were deliberately kept minimal to avoid
storage-pool ordering issues during initial preseed application. Guests
should get explicit CPU/memory/disk limits and no host devices unless needed
(least privilege).
